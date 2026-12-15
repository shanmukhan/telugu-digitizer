"""End-to-end verification tests for book-specific OCR correction learning.

Covers all 7 acceptance scenarios:
  1. Basic learning (5 approved reference pages -> page 6 via separate API/background job)
  2. Repeated OCR mistakes, recurring char patterns, book-specific names, and classical style preservation
  3. Strict book isolation (Book A vs. Book B vs. Book C)
  4. Application restart persistence (full app/engine/executor teardown & rebuild)
  5. Context-aware correction (no blind global replacement of valid/ambiguous Telugu words)
  6. Incremental learning (new corrections approved on page 6 -> applied on page 7)
  7. Negative test (unapproved drafts, reverted edits, and unapproved auto-applied outputs never become authoritative)
"""

from __future__ import annotations

import io
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

import pymupdf
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select, text

from src.api.app import create_app
from src.core.config import AppSettings
from src.db.models import (
    Book,
    BookPage,
    CorrectionMemory,
    DocumentTextBlock,
    DocumentTextVersion,
    OCRBlock,
    ReviewEdit,
)
from src.db.session import build_engine
from src.ocr.base import OCRProvider
from src.services.calibration_service import build_book_language_profile

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://telugu_digitizer:telugu_digitizer@127.0.0.1:5432/telugu_digitizer_test",
)


class ScriptedBookOCRProvider(OCRProvider):
    """Deterministic local OCR provider returning scripted Telugu lines per (book_id, page_number).

    Runs through the real FastAPI endpoints, PostgreSQL DB, OCRJobExecutor background threads,
    and post-OCR ``apply_learned_corrections_to_page_blocks()`` stage without OCR engine variance.
    """

    engine_name = "tesseract"
    model_id = "tesseract-5-tel-best"
    engine_version = "5.5.0-scripted"

    def __init__(self, lines_by_book_and_page: dict[tuple[str, int], list[str]]) -> None:
        self._lines = lines_by_book_and_page

    def provider_metadata(self) -> dict[str, Any]:
        return {
            "engine": self.engine_name,
            "engine_version": self.engine_version,
            "model_id": self.model_id,
            "language": "tel",
        }

    def recognize(self, image_path: Path) -> dict[str, Any]:
        # Page images live under .../pages/<book_id>/page-0001.png (or preprocessed/.../<book_id>/...)
        path_str = str(image_path)
        page_match = re.search(r"page-(\d{4})", image_path.name)
        page_num = int(page_match.group(1)) if page_match else 1
        book_id = image_path.parent.name
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", book_id):
            uuid_match = re.search(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", path_str)
            book_id = uuid_match.group(0) if uuid_match else ""

        lines = self._lines.get((book_id, page_num)) or self._lines.get(("*", page_num)) or ["తెలుగు పరీక్ష"]
        blocks = []
        for idx, line in enumerate(lines):
            y1 = 20 + idx * 40
            y2 = y1 + 30
            blocks.append(
                {
                    "block_index": idx,
                    "block_type": "text_line",
                    "text": line,
                    "confidence": 82.0,
                    "polygon": [[20, y1], [500, y1], [500, y2], [20, y2]],
                    "bbox": [20, y1, 500, y2],
                    "reading_order": idx,
                }
            )
        return {
            "engine": self.engine_name,
            "model_id": self.model_id,
            "engine_version": self.engine_version,
            "language": "tel",
            "config": {"lang": "tel", "oem": 1, "psm": 6},
            "elapsed_ms": 5,
            "blocks": blocks,
            "text": "\n".join(lines),
            "full_text": "\n".join(lines),
            "raw_payload": {"txt": "\n".join(lines), "tsv": ""},
        }


def _build_blank_scanned_pdf(page_count: int) -> bytes:
    """Create a fast N-page scanned-image PDF so book upload & rasterization take milliseconds."""
    doc = pymupdf.open()
    for i in range(page_count):
        # Distinct tiny pixel so each book gets a unique SHA-256 when page_count differs or salt varies.
        img = Image.new("RGB", (600, 180), (255, 255, max(200, 255 - i)))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        page = doc.new_page(width=200.0, height=60.0)
        page.insert_image(page.rect, stream=buf.getvalue())
    data = doc.tobytes()
    doc.close()
    return data


def _build_salted_scanned_pdf(page_count: int, salt: int) -> bytes:
    doc = pymupdf.open()
    for i in range(page_count):
        img = Image.new("RGB", (600, 180), (max(180, 255 - salt), 255, max(200, 255 - i)))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        page = doc.new_page(width=200.0, height=60.0)
        page.insert_image(page.rect, stream=buf.getvalue())
    data = doc.tobytes()
    doc.close()
    return data


def _wait_for_run(client: TestClient, run_id: str, timeout_sec: float = 20.0) -> dict[str, Any]:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        st = client.get(f"/api/v1/ocr-runs/{run_id}").json()
        if st["status"] in ("completed", "partial", "failed"):
            return st
        time.sleep(0.05)
    raise AssertionError(f"OCR run {run_id} did not finish within {timeout_sec}s")


def _install_scripted_provider(app, scripted: dict[tuple[str, int], list[str]]) -> None:
    provider = ScriptedBookOCRProvider(scripted)
    app.state.ocr_executor.get_provider = lambda _engine, tesseract_psm=6: provider


@pytest.fixture()
def learning_env(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[1]
    engine = build_engine(TEST_DB_URL)
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:
        engine.dispose()
        pytest.skip(f"PostgreSQL test DB unavailable: {exc}")

    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
    engine.dispose()

    alembic_cfg = Config(str(repo_root / "alembic.ini"))
    alembic_cfg.set_main_option("sqlalchemy.url", TEST_DB_URL)
    os.environ["DATABASE_URL"] = TEST_DB_URL
    try:
        command.upgrade(alembic_cfg, "head")
        settings = AppSettings(
            database_url=TEST_DB_URL,
            workspace_dir=(tmp_path / "workspace").resolve(),
            tessdata_dir=(repo_root / "models" / "tesseract" / "tessdata").resolve(),
            tesseract_cmd=None,
            api_host="127.0.0.1",
            api_port=8000,
            max_upload_mb=50,
            max_pdf_pages=200,
            default_render_dpi=300,
            paddle_device="cpu",
            lexicon_path=(repo_root / "models" / "lexicon" / "telugu_lexicon.tsv.gz").resolve(),
        )
        scripted: dict[tuple[str, int], list[str]] = {}
        app = create_app(settings)
        _install_scripted_provider(app, scripted)
        with TestClient(app) as client:
            yield client, app, settings, scripted
    finally:
        os.environ.pop("DATABASE_URL", None)


def _upload_book(client: TestClient, title: str, page_count: int, salt: int = 0) -> str:
    pdf = _build_salted_scanned_pdf(page_count, salt=salt)
    resp = client.post(
        "/api/v1/books",
        files={"file": (f"{title.lower().replace(' ', '_')}.pdf", pdf, "application/pdf")},
        data={"title": title},
    )
    assert resp.status_code == 201
    return resp.json()["book_id"]


def _run_ocr_range(client: TestClient, book_id: str, start: int, end: int) -> dict[str, Any]:
    resp = client.post(
        f"/api/v1/books/{book_id}/ocr-runs",
        json={
            "engines": ["tesseract_tel_best"],
            "page_range": {"start": start, "end": end},
        },
    )
    assert resp.status_code == 202
    return _wait_for_run(client, resp.json()["ocr_run_id"])


# ---------------------------------------------------------------------------
# Test 1: Basic learning (5 approved reference pages -> page 6 via separate API call)
# ---------------------------------------------------------------------------


def test_01_basic_learning_five_approved_pages_applied_on_page_6(learning_env) -> None:
    client, app, _settings, scripted = learning_env
    book_id = _upload_book(client, "Telugu Novel", page_count=6, salt=1)

    for p in range(1, 6):
        scripted[(book_id, p)] = [f"అధ్యాయం {p} పస్తకం హ్రౌదరాబాదు నందు ముద్రితమైంది"]
    scripted[(book_id, 6)] = ["ఆరవ పుటలో పస్తకం హ్రౌదరాబాదు గురించి వివరించబడింది"]

    # Step 1: OCR pages 1-5 using standard OCR endpoint.
    st_1_5 = _run_ocr_range(client, book_id, 1, 5)
    assert st_1_5["status"] == "completed"

    # Step 2: Manually correct pages 1-5 (even without manually setting add_to_correction_memory)
    # and mark all 5 pages as approved reference pages.
    for p in range(1, 6):
        rev = client.get(f"/api/v1/books/{book_id}/pages/{p}/review").json()
        blk = rev["blocks"][0]
        fixed = blk["raw_text"].replace("పస్తకం", "పుస్తకం").replace("హ్రౌదరాబాదు", "హైదరాబాదు")
        res = client.post(
            f"/api/v1/ocr-blocks/{blk['block_id']}/edits",
            json={"edited_text": fixed, "action": "corrected", "add_to_correction_memory": False},
        )
        assert res.status_code == 201
        ap = client.patch(
            f"/api/v1/books/{book_id}/pages/{p}/review-status",
            json={"review_status": "approved"},
        )
        assert ap.status_code == 200

    # Confirm calibration status sees 5 approved reference pages and learned book rules.
    cal = client.get(f"/api/v1/books/{book_id}/calibration").json()
    assert cal["approved_reference_pages_count"] == 5
    assert cal["learned_word_rules_count"] >= 2
    assert cal["book_vocab_size"] >= 4

    # Step 3: Process page 6 in a completely separate standard OCR API request.
    st_6 = _run_ocr_range(client, book_id, 6, 6)
    assert st_6["status"] == "completed"

    rev6 = client.get(f"/api/v1/books/{book_id}/pages/6/review").json()
    blk6 = rev6["blocks"][0]
    # Immutable raw OCR must never be overwritten.
    assert blk6["raw_text"] == "ఆరవ పుటలో పస్తకం హ్రౌదరాబాదు గురించి వివరించబడింది"
    # Post-OCR stage must have retrieved & applied both learned corrections.
    assert blk6["current_text"] == "ఆరవ పుటలో పుస్తకం హైదరాబాదు గురించి వివరించబడింది"
    assert blk6["latest_action"] == "auto_applied"
    assert blk6["auto_applied_flag"] is True
    assert len(blk6["auto_applied_rules"]) == 2

    # Unapproved page 6 must NOT have polluted DocumentTextBlock(origin='human_approved').
    with app.state.session_factory() as db:
        p6 = db.scalars(
            select(BookPage).where(BookPage.book_id == uuid.UUID(book_id), BookPage.page_number == 6)
        ).one()
        doc_blocks_p6 = list(
            db.scalars(select(DocumentTextBlock).where(DocumentTextBlock.book_page_id == p6.id)).all()
        )
        assert doc_blocks_p6 == []


# ---------------------------------------------------------------------------
# Test 2: Repeated OCR mistakes, book-specific names, and classical style preservation
# ---------------------------------------------------------------------------


def test_02_repeated_ocr_mistakes_book_names_and_classical_style(learning_env) -> None:
    client, _app, _settings, scripted = learning_env
    book_id = _upload_book(client, "Classical Kavya", page_count=7, salt=2)

    # Pages 1-5 teach:
    #   - Recurring char confusion 'ఢ' -> 'ధ' across 2 distinct words ('అఢ్యాయం'->'అధ్యాయం', 'గ్రంఢము'->'గ్రంథము' / 'ప్రఢానం'->'ప్రధానం')
    #   - A book-specific place/character name 'సురవరపురము' & 'ధర్మపాలుడు' (NOT in standard dictionary)
    #   - Classical Telugu style word 'చెప్పెదను' & classical nakara-pollu 'ఆమెన్‍' verified by human
    scripted[(book_id, 1)] = ["అఢ్యాయం ఒకటి సురవరపురము రాజు ధర్మపాలుడు చెప్పెదను"]
    scripted[(book_id, 2)] = ["ప్రఢానం కథ సురవరపురము లోని ధర్మపాలుడు చెప్పెదను"]
    scripted[(book_id, 3)] = ["అఢ్యాయం మూడు విఢానం సురవరపురము చరిత్ర"]
    scripted[(book_id, 4)] = ["ప్రఢానం అంశం ధర్మపాలుడు గారి శాసనం"]
    scripted[(book_id, 5)] = ["విఢానం ప్రకారం చెప్పెదను సురవరపురము"]
    # Page 6 has:
    #   - Repeated word mistakes ('అఢ్యాయం', 'ప్రఢానం')
    #   - Unseen OCR corruption of book-specific character name 'ఢర్మపాలుడు' (via learned 'ఢ'->'ధ' + book_vocab!)
    #   - Classical word 'చెప్పెదను' that must stay untouched (never modernized!)
    scripted[(book_id, 6)] = ["అఢ్యాయం ఆరు ప్రఢానం ఢర్మపాలుడు చెప్పెదను"]
    # Page 7 has another occurrence of repeated mistake 'విఢానం'
    scripted[(book_id, 7)] = ["ఈ విఢానం సురవరపురము ప్రజలకు తెలుసు"]

    _run_ocr_range(client, book_id, 1, 5)
    replacements = {"అఢ్యాయం": "అధ్యాయం", "ప్రఢానం": "ప్రధానం", "విఢానం": "విధానం"}
    for p in range(1, 6):
        rev = client.get(f"/api/v1/books/{book_id}/pages/{p}/review").json()
        blk = rev["blocks"][0]
        fixed = blk["raw_text"]
        for bad, good in replacements.items():
            fixed = fixed.replace(bad, good)
        client.post(
            f"/api/v1/books/{book_id}/pages/{p}/batch-save",
            json={
                "edits": [{"block_id": blk["block_id"], "edited_text": fixed}],
                "approve_remaining_blocks": True,
                "mark_page_approved": True,
            },
        )

    st_6_7 = _run_ocr_range(client, book_id, 6, 7)
    assert st_6_7["status"] == "completed"

    rev6 = client.get(f"/api/v1/books/{book_id}/pages/6/review").json()
    blk6 = rev6["blocks"][0]
    assert blk6["current_text"] == "అధ్యాయం ఆరు ప్రధానం ధర్మపాలుడు చెప్పెదను"
    assert any(r["unit_type"] == "char_pattern" and r["replacement"] == "ధర్మపాలుడు" for r in blk6["auto_applied_rules"])

    rev7 = client.get(f"/api/v1/books/{book_id}/pages/7/review").json()
    assert rev7["blocks"][0]["current_text"] == "ఈ విధానం సురవరపురము ప్రజలకు తెలుసు"


# ---------------------------------------------------------------------------
# Test 3: Book isolation (Book A must NEVER use Book B's corrections)
# ---------------------------------------------------------------------------


def test_03_book_isolation_prevents_cross_book_leakage(learning_env) -> None:
    client, _app, _settings, scripted = learning_env
    book_a = _upload_book(client, "Book A", page_count=3, salt=3)
    book_b = _upload_book(client, "Book B", page_count=4, salt=4)
    book_c = _upload_book(client, "Book C Clean", page_count=2, salt=5)

    # Book B corrects 'పస్తకం' -> 'గ్రంథం' across 3 pages (even promoting one to global_suggestion!).
    for p in (1, 2, 3):
        scripted[(book_b, p)] = [f"పుట {p} పస్తకం చదువు"]
    scripted[(book_a, 1)] = ["పుట ఒకటి పస్తకం చదువు"]
    scripted[(book_a, 2)] = ["పుట రెండు పస్తకం చదువు"]
    scripted[(book_a, 3)] = ["పుట మూడు పస్తకం చదువు"]
    scripted[(book_c, 1)] = ["ఇది పస్తకం మాత్రమే"]
    scripted[(book_c, 2)] = ["రెండవ పస్తకం ఇక్కడ"]

    _run_ocr_range(client, book_b, 1, 3)
    for p in (1, 2, 3):
        rev = client.get(f"/api/v1/books/{book_b}/pages/{p}/review").json()
        blk = rev["blocks"][0]
        # Default scope must now be book_only; also explicitly create a global_suggestion rule on page 3.
        scope = "global_suggestion" if p == 3 else None
        payload: dict[str, Any] = {
            "edited_text": blk["raw_text"].replace("పస్తకం", "గ్రంథం"),
            "action": "corrected",
            "add_to_correction_memory": True,
        }
        if scope:
            payload["memory_scope"] = scope
        r = client.post(f"/api/v1/ocr-blocks/{blk['block_id']}/edits", json=payload)
        assert r.status_code == 201
        if p == 3:
            # Reinforce Book B's global rule to approved_count=3 to prove it STILL never leaks into Book A/C!
            cm_id = r.json()["correction_memory_id"]
            client.post(f"/api/v1/corrections/{cm_id}/approve")
            client.post(f"/api/v1/corrections/{cm_id}/approve")
        client.patch(f"/api/v1/books/{book_b}/pages/{p}/review-status", json={"review_status": "approved"})

    # Book A corrects 'పస్తకం' -> 'పుస్తకం' on pages 1-2.
    _run_ocr_range(client, book_a, 1, 2)
    for p in (1, 2):
        rev = client.get(f"/api/v1/books/{book_a}/pages/{p}/review").json()
        blk = rev["blocks"][0]
        client.post(
            f"/api/v1/books/{book_a}/pages/{p}/batch-save",
            json={
                "edits": [{"block_id": blk["block_id"], "edited_text": blk["raw_text"].replace("పస్తకం", "పుస్తకం")}],
                "approve_remaining_blocks": True,
                "mark_page_approved": True,
            },
        )

    # Process Book A page 3 -> MUST use Book A's 'పుస్తకం', NEVER Book B's 'గ్రంథం'.
    _run_ocr_range(client, book_a, 3, 3)
    rev_a3 = client.get(f"/api/v1/books/{book_a}/pages/3/review").json()
    assert rev_a3["blocks"][0]["current_text"] == "పుట మూడు పుస్తకం చదువు"

    # Process Book C (no corrections of its own) -> MUST NOT auto-apply Book B's or Book A's rules!
    _run_ocr_range(client, book_c, 1, 2)
    rev_c2 = client.get(f"/api/v1/books/{book_c}/pages/2/review").json()
    assert rev_c2["blocks"][0]["current_text"] == "రెండవ పస్తకం ఇక్కడ"
    assert rev_c2["blocks"][0]["latest_action"] is None


# ---------------------------------------------------------------------------
# Test 4: Application restart persistence
# ---------------------------------------------------------------------------


def test_04_application_restart_preserves_and_applies_book_learning(learning_env) -> None:
    client, _app, settings, scripted = learning_env
    book_id = _upload_book(client, "Restart Persistence Book", page_count=6, salt=6)

    for p in range(1, 6):
        scripted[(book_id, p)] = [f"పుట {p} పబ్లీషన్ హ్రౌదరాబాదు"]
    scripted[(book_id, 6)] = ["చివరి పుటలో పబ్లీషన్ హ్రౌదరాబాదు పేరు ఉంది"]

    _run_ocr_range(client, book_id, 1, 5)
    for p in range(1, 6):
        rev = client.get(f"/api/v1/books/{book_id}/pages/{p}/review").json()
        blk = rev["blocks"][0]
        fixed = blk["raw_text"].replace("పబ్లీషన్", "పబ్లికేషన్స్").replace("హ్రౌదరాబాదు", "హైదరాబాదు")
        client.post(
            f"/api/v1/books/{book_id}/pages/{p}/batch-save",
            json={
                "edits": [{"block_id": blk["block_id"], "edited_text": fixed}],
                "approve_remaining_blocks": True,
                "mark_page_approved": True,
            },
        )

    # Simulate a complete backend process restart: brand-new FastAPI app, SQLAlchemy engine, and OCRJobExecutor.
    restarted_app = create_app(settings)
    _install_scripted_provider(restarted_app, scripted)
    with TestClient(restarted_app) as restarted_client:
        st_6 = _run_ocr_range(restarted_client, book_id, 6, 6)
        assert st_6["status"] == "completed"

        rev6 = restarted_client.get(f"/api/v1/books/{book_id}/pages/6/review").json()
        blk6 = rev6["blocks"][0]
        assert blk6["raw_text"] == "చివరి పుటలో పబ్లీషన్ హ్రౌదరాబాదు పేరు ఉంది"
        assert blk6["current_text"] == "చివరి పుటలో పబ్లికేషన్స్ హైదరాబాదు పేరు ఉంది"
        assert blk6["latest_action"] == "auto_applied"


# ---------------------------------------------------------------------------
# Test 5: Context-aware correction (no blind global replacement of valid words)
# ---------------------------------------------------------------------------


def test_05_context_aware_correction_does_not_blindly_replace_valid_words(learning_env) -> None:
    client, _app, _settings, scripted = learning_env
    book_id = _upload_book(client, "Context Aware Book", page_count=6, salt=7)

    # Valid Telugu word 'కల' ("dream") is OCR'd by mistake for 'కళ' ("art") ONLY in "నాట్య కల గొప్పది".
    # Also 'పదం' has two different valid targets depending on left context: 'తెలుగు పదం' -> 'తెలుగు పద్యం', 'కవి పదం' -> 'కవి పాదం'.
    scripted[(book_id, 1)] = ["నాట్య కల గొప్పది", "రాత్రి మంచి కల వచ్చింది"]
    scripted[(book_id, 2)] = ["నాట్య కల గొప్పది", "తెలుగు పదం బాగుంది"]
    scripted[(book_id, 3)] = ["నాట్య కల గొప్పది", "కవి పదం బాగుంది"]
    scripted[(book_id, 4)] = ["తెలుగు పదం బాగుంది"]
    scripted[(book_id, 5)] = ["కవి పదం బాగుంది"]
    scripted[(book_id, 6)] = [
        "నాట్య కల గొప్పది",          # Context matches 'కల -> కళ' -> MUST apply
        "రాత్రి మంచి కల వచ్చింది",   # Valid word 'కల' in dream context -> MUST NOT blindly replace!
        "అతని కల నిజమైంది",          # Valid word 'కల' in unrelated context -> MUST NOT blindly replace!
        "తెలుగు పదం బాగుంది",        # Left context 'తెలుగు' -> MUST resolve conflict to 'పద్యం'
        "కవి పదం బాగుంది",           # Left context 'కవి' -> MUST resolve conflict to 'పాదం'
        "కొత్త పదం బాగుంది",          # Ambiguous context -> MUST NOT guess!
    ]

    _run_ocr_range(client, book_id, 1, 5)
    # Apply context-specific corrections on pages 1-5 and approve all 5 pages.
    page_edits = {
        1: [("నాట్య కల గొప్పది", "నాట్య కళ గొప్పది")],
        2: [("నాట్య కల గొప్పది", "నాట్య కళ గొప్పది"), ("తెలుగు పదం బాగుంది", "తెలుగు పద్యం బాగుంది")],
        3: [("నాట్య కల గొప్పది", "నాట్య కళ గొప్పది"), ("కవి పదం బాగుంది", "కవి పాదం బాగుంది")],
        4: [("తెలుగు పదం బాగుంది", "తెలుగు పద్యం బాగుంది")],
        5: [("కవి పదం బాగుంది", "కవి పాదం బాగుంది")],
    }
    for p, pairs in page_edits.items():
        rev = client.get(f"/api/v1/books/{book_id}/pages/{p}/review").json()
        edits_payload = []
        for blk in rev["blocks"]:
            for src, dst in pairs:
                if blk["raw_text"] == src:
                    edits_payload.append({"block_id": blk["block_id"], "edited_text": dst})
        client.post(
            f"/api/v1/books/{book_id}/pages/{p}/batch-save",
            json={"edits": edits_payload, "approve_remaining_blocks": True, "mark_page_approved": True},
        )

    # Process page 6 and verify strict context-aware behavior on all 6 lines!
    st_6 = _run_ocr_range(client, book_id, 6, 6)
    assert st_6["status"] == "completed"

    rev6 = client.get(f"/api/v1/books/{book_id}/pages/6/review").json()
    by_raw = {b["raw_text"]: b for b in rev6["blocks"]}

    assert by_raw["నాట్య కల గొప్పది"]["current_text"] == "నాట్య కళ గొప్పది"
    assert by_raw["నాట్య కల గొప్పది"]["latest_action"] == "auto_applied"

    # Valid word 'కల' must NOT be blindly overwritten in non-matching contexts (even with approved_count=3!).
    assert by_raw["రాత్రి మంచి కల వచ్చింది"]["current_text"] == "రాత్రి మంచి కల వచ్చింది"
    assert by_raw["రాత్రి మంచి కల వచ్చింది"]["latest_action"] is None
    assert by_raw["అతని కల నిజమైంది"]["current_text"] == "అతని కల నిజమైంది"
    assert by_raw["అతని కల నిజమైంది"]["latest_action"] is None

    # Conflicting rules resolve strictly by context and stay untouched when ambiguous.
    assert by_raw["తెలుగు పదం బాగుంది"]["current_text"] == "తెలుగు పద్యం బాగుంది"
    assert by_raw["కవి పదం బాగుంది"]["current_text"] == "కవి పాదం బాగుంది"
    assert by_raw["కొత్త పదం బాగుంది"]["current_text"] == "కొత్త పదం బాగుంది"
    assert by_raw["కొత్త పదం బాగుంది"]["latest_action"] is None


# ---------------------------------------------------------------------------
# Test 6: Incremental learning (new approved page 6 rules available to page 7)
# ---------------------------------------------------------------------------


def test_06_incremental_learning_from_later_approved_pages(learning_env) -> None:
    client, _app, _settings, scripted = learning_env
    book_id = _upload_book(client, "Incremental Learning Book", page_count=7, salt=8)

    for p in range(1, 6):
        scripted[(book_id, p)] = [f"పుట {p} పస్తకం మంచిది"]
    # Page 6 introduces a brand-new OCR error 'విద్యాలయమ' alongside the earlier 'పస్తకం'.
    scripted[(book_id, 6)] = ["పుట ఆరు పస్తకం విద్యాలయమ లో ఉంది"]
    scripted[(book_id, 7)] = ["పుట ఏడు పస్తకం విద్యాలయమ నుండి వచ్చింది"]

    # Initial calibration on pages 1-5.
    _run_ocr_range(client, book_id, 1, 5)
    for p in range(1, 6):
        rev = client.get(f"/api/v1/books/{book_id}/pages/{p}/review").json()
        blk = rev["blocks"][0]
        client.post(
            f"/api/v1/books/{book_id}/pages/{p}/batch-save",
            json={
                "edits": [{"block_id": blk["block_id"], "edited_text": blk["raw_text"].replace("పస్తకం", "పుస్తకం")}],
                "approve_remaining_blocks": True,
                "mark_page_approved": True,
            },
        )

    # Process page 6 -> 'పస్తకం' is fixed automatically, 'విద్యాలయమ' is still raw.
    _run_ocr_range(client, book_id, 6, 6)
    rev6 = client.get(f"/api/v1/books/{book_id}/pages/6/review").json()
    blk6 = rev6["blocks"][0]
    assert blk6["current_text"] == "పుట ఆరు పుస్తకం విద్యాలయమ లో ఉంది"

    # Human corrects 'విద్యాలయమ' -> 'విద్యాలయము' on page 6 (with add_to_correction_memory=False)
    # and approves page 6 -> incremental harvesting MUST capture it for page 7!
    client.post(
        f"/api/v1/ocr-blocks/{blk6['block_id']}/edits",
        json={
            "edited_text": "పుట ఆరు పుస్తకం విద్యాలయము లో ఉంది",
            "action": "corrected",
            "add_to_correction_memory": False,
        },
    )
    client.patch(f"/api/v1/books/{book_id}/pages/6/review-status", json={"review_status": "approved"})

    # Process page 7 -> MUST apply BOTH the page 1-5 rule AND the new page 6 rule!
    _run_ocr_range(client, book_id, 7, 7)
    rev7 = client.get(f"/api/v1/books/{book_id}/pages/7/review").json()
    assert rev7["blocks"][0]["current_text"] == "పుట ఏడు పుస్తకం విద్యాలయము నుండి వచ్చింది"


# ---------------------------------------------------------------------------
# Test 7: Negative test — unapproved drafts, reverted edits, and unapproved
# auto-applied outputs MUST NOT become authoritative training data
# ---------------------------------------------------------------------------


def test_07_negative_unapproved_drafts_reverts_and_auto_applied_not_authoritative(learning_env) -> None:
    client, app, _settings, scripted = learning_env
    book_id = _upload_book(client, "Negative Safety Book", page_count=5, salt=9)

    scripted[(book_id, 1)] = ["ఇది తప్పుడ్రాఫ్ట్ పదం"]         # Page 1 will stay UNAPPROVED (in_review)
    scripted[(book_id, 2)] = ["ఇది నగరమ మార్పు"]               # Page 2 edited then REVERTED before approval
    scripted[(book_id, 3)] = ["ఇది పస్తకం సవరణ"]               # Page 3 genuinely corrected & APPROVED
    scripted[(book_id, 4)] = ["పస్తకం మరియు తప్పుడ్రాఫ్ట్ నగరమ కొత్తఆటోపదం"]  # Page 4 stays UNAPPROVED after OCR
    scripted[(book_id, 5)] = ["పస్తకం తప్పుడ్రాఫ్ట్ నగరమ"]

    _run_ocr_range(client, book_id, 1, 3)

    # Page 1: Save draft edit WITHOUT approving page 1 and WITHOUT adding to memory.
    blk1 = client.get(f"/api/v1/books/{book_id}/pages/1/review").json()["blocks"][0]
    client.post(
        f"/api/v1/ocr-blocks/{blk1['block_id']}/edits",
        json={
            "edited_text": "ఇది సరైనడ్రాఫ్ట్ పదం",
            "action": "corrected",
            "add_to_correction_memory": False,
        },
    )
    assert client.get(f"/api/v1/books/{book_id}/pages/1/review").json()["review_status"] == "in_review"

    # Page 2: Edit then REVERT back to raw OCR, then approve page 2.
    blk2 = client.get(f"/api/v1/books/{book_id}/pages/2/review").json()["blocks"][0]
    client.post(
        f"/api/v1/ocr-blocks/{blk2['block_id']}/edits",
        json={"edited_text": "ఇది నగరము మార్పు", "action": "corrected", "add_to_correction_memory": False},
    )
    client.post(
        f"/api/v1/ocr-blocks/{blk2['block_id']}/edits",
        json={"edited_text": blk2["raw_text"], "action": "reverted"},
    )
    client.patch(f"/api/v1/books/{book_id}/pages/2/review-status", json={"review_status": "approved"})

    # Page 3: Real approved correction ('పస్తకం' -> 'పుస్తకం').
    blk3 = client.get(f"/api/v1/books/{book_id}/pages/3/review").json()["blocks"][0]
    client.post(
        f"/api/v1/books/{book_id}/pages/3/batch-save",
        json={
            "edits": [{"block_id": blk3["block_id"], "edited_text": "ఇది పుస్తకం సవరణ"}],
            "approve_remaining_blocks": True,
            "mark_page_approved": True,
        },
    )

    # Record approved_count of 'పస్తకం -> పుస్తకం' BEFORE page 4 runs.
    with app.state.session_factory() as db:
        rule_before = db.scalars(
            select(CorrectionMemory).where(
                CorrectionMemory.book_id == uuid.UUID(book_id),
                CorrectionMemory.incorrect_text == "పస్తకం",
            )
        ).one()
        approved_before = rule_before.approved_count

    # Process page 4 (remains unapproved).
    _run_ocr_range(client, book_id, 4, 4)
    rev4 = client.get(f"/api/v1/books/{book_id}/pages/4/review").json()
    blk4 = rev4["blocks"][0]
    # ONLY page 3's approved rule applies; page 1's unapproved draft and page 2's reverted edit MUST NOT apply!
    assert blk4["current_text"] == "పుస్తకం మరియు తప్పుడ్రాఫ్ట్ నగరమ కొత్తఆటోపదం"
    assert blk4["latest_action"] == "auto_applied"

    # Verify page 4's unapproved auto_applied output did NOT become authoritative training data:
    with app.state.session_factory() as db:
        book_row = db.get(Book, uuid.UUID(book_id))
        assert book_row is not None
        profile = build_book_language_profile(db, book_row)
        # Unapproved page 1 draft word and unapproved page 4 auto-applied line token MUST NOT be in book_vocab.
        assert not profile.has_word("సరైనడ్రాఫ్ట్")
        assert not profile.has_word("కొత్తఆటోపదం")
        assert not profile.has_word("నగరము")
        # Approved page 3 word IS in book_vocab.
        assert profile.has_word("పుస్తకం")

        # Auto-applying on page 4 MUST NOT self-increment approved_count without human validation!
        rule_after = db.scalars(
            select(CorrectionMemory).where(
                CorrectionMemory.book_id == uuid.UUID(book_id),
                CorrectionMemory.incorrect_text == "పస్తకం",
            )
        ).one()
        assert rule_after.approved_count == approved_before

        # No DocumentTextBlock created for unapproved page 4.
        p4 = db.scalars(
            select(BookPage).where(BookPage.book_id == uuid.UUID(book_id), BookPage.page_number == 4)
        ).one()
        assert list(db.scalars(select(DocumentTextBlock).where(DocumentTextBlock.book_page_id == p4.id)).all()) == []
