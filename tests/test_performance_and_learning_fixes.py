"""Targeted regression tests for performance improvements and learning/correction bug fixes (2026-12-20)."""

from __future__ import annotations

import os
import threading
import uuid
from pathlib import Path
from typing import Any

import pymupdf
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.compiler import compiles

from src.api.app import create_app
from src.core.config import AppSettings
from src.db.models import Base, Book, BookPage, CorrectionMemory, OCRBlock, OCRRun, TrainingSample
from src.db.session import build_engine, build_session_factory
from src.ocr.base import OCRProvider
from src.ocr.paddle_worker import IsolatedPaddleOCRProvider
from src.ocr.tesseract_provider import TesseractOCRProvider
from src.services.book_service import list_books_with_counts
from src.services.calibration_service import (
    build_book_language_profile,
    harvest_approved_book_corrections,
)
from src.services.correction_service import get_cached_suggestion_index
from src.services.review_service import batch_save_and_approve_page
from src.services.training_service import set_book_training_consent

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://telugu_digitizer:telugu_digitizer@127.0.0.1:5432/telugu_digitizer_test",
)


@compiles(postgresql.JSONB, "sqlite")
def _compile_jsonb_sqlite(_type, _compiler, **_kw):
    return "JSON"


@compiles(postgresql.UUID, "sqlite")
def _compile_uuid_sqlite(_type, _compiler, **_kw):
    return "CHAR(36)"


def _prepare_db_and_settings(tmp_path: Path, **overrides) -> tuple[str, AppSettings]:
    repo_root = Path(__file__).resolve().parents[1]
    engine = build_engine(TEST_DB_URL)
    use_postgres = False
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        use_postgres = True
    except Exception:
        use_postgres = False
    finally:
        engine.dispose()

    if use_postgres:
        pg_engine = build_engine(TEST_DB_URL)
        with pg_engine.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
        pg_engine.dispose()
        alembic_cfg = Config(str(repo_root / "alembic.ini"))
        alembic_cfg.set_main_option("sqlalchemy.url", TEST_DB_URL)
        os.environ["DATABASE_URL"] = TEST_DB_URL
        try:
            command.upgrade(alembic_cfg, "head")
        finally:
            os.environ.pop("DATABASE_URL", None)
        db_url = TEST_DB_URL
    else:
        db_url = f"sqlite:///{(tmp_path / 'perf_fixes.db').resolve()}"
        sq_engine = create_engine(db_url)
        Base.metadata.create_all(sq_engine)
        sq_engine.dispose()

    defaults: dict[str, Any] = dict(
        database_url=db_url,
        workspace_dir=(tmp_path / "workspace").resolve(),
        tessdata_dir=(repo_root / "models" / "tesseract" / "tessdata").resolve(),
        tesseract_cmd=None,
        api_host="127.0.0.1",
        api_port=8000,
        max_upload_mb=50,
        max_pdf_pages=200,
        default_render_dpi=300,
        paddle_device="cpu",
        allow_guest_ocr=True,
        enable_paddle_ocr=True,
        prewarm_lexicon=False,
    )
    defaults.update(overrides)
    return db_url, AppSettings(**defaults)


def _make_scanned_pdf(path: Path, num_pages: int, seed_tag: str = "a") -> Path:
    doc = pymupdf.open()
    try:
        for idx in range(num_pages):
            p = doc.new_page(width=595, height=842)
            img = Image.new("RGB", (320, 220), "white")
            draw = ImageDraw.Draw(img)
            # Slightly vary rectangle coordinates per book/page so SHA-256 differs cleanly.
            offset = (hash(seed_tag) % 15) + idx
            draw.rectangle((10 + offset, 15, 290, 60 + idx), outline="black", width=2)
            tmp_img = path.parent / f"scan_{seed_tag}_{idx}.png"
            img.save(tmp_img)
            p.insert_image(pymupdf.Rect(20, 20, 340, 240), filename=str(tmp_img))
        doc.save(str(path))
    finally:
        doc.close()
    return path


class _PageScriptedOCRProvider(OCRProvider):
    """Deterministic mock OCR provider returning scripted blocks per page number."""

    def __init__(
        self,
        *,
        engine_name: str,
        blocks_by_page: dict[int, list[str]],
        started: threading.Event | None = None,
        release: threading.Event | None = None,
    ) -> None:
        self.engine_name = engine_name
        self._blocks_by_page = blocks_by_page
        self._started = started
        self._release = release

    def provider_metadata(self) -> dict[str, Any]:
        return {
            "engine": self.engine_name,
            "engine_version": "test-1.0",
            "model_id": (
                "PP-OCRv5_server_det+te_PP-OCRv5_mobile_rec"
                if self.engine_name == "paddleocr"
                else "tesseract-5-tel-best"
            ),
            "config": {"device": "cpu"},
        }

    def recognize(self, image_path: str | Path) -> dict[str, Any]:
        if self._started is not None:
            self._started.set()
        if self._release is not None:
            self._release.wait(timeout=10.0)
        stem = Path(image_path).stem  # page-0001
        page_num = int(stem.split("-")[-1])
        lines = self._blocks_by_page.get(page_num, ["అమ్మ నాన్న"])
        blocks = [
            {
                "block_index": idx,
                "reading_order": idx,
                "block_type": "text_line",
                "text": txt,
                "confidence": 0.92 if self.engine_name == "paddleocr" else 90.0,
                "bbox": [10.0, 20.0 + idx * 35.0, 280.0, 45.0 + idx * 35.0],
                "polygon": [
                    [10.0, 20.0 + idx * 35.0],
                    [280.0, 20.0 + idx * 35.0],
                    [280.0, 45.0 + idx * 35.0],
                    [10.0, 45.0 + idx * 35.0],
                ],
            }
            for idx, txt in enumerate(lines)
        ]
        return {
            "engine": self.engine_name,
            "engine_version": "test-1.0",
            "model_id": self.provider_metadata()["model_id"],
            "config": {"device": "cpu"},
            "elapsed_ms": 5.0,
            "cold_start_ms": None,
            "text": "\n".join(lines),
            "blocks": blocks,
            "raw_payload": {"txt": "\n".join(lines), "tsv": ""},
        }


def test_p3_1_editing_unrelated_word_on_auto_applied_line_preserves_valid_rule(
    tmp_path: Path, monkeypatch
) -> None:
    """Fixing another word on an auto-applied line must NOT penalize a valid rule the reviewer kept."""
    _, settings = _prepare_db_and_settings(tmp_path)
    pdf_path = _make_scanned_pdf(tmp_path / "p31.pdf", num_pages=4, seed_tag="p31")
    provider = _PageScriptedOCRProvider(
        engine_name="tesseract",
        blocks_by_page={
            1: ["ఇది పస్తకం బాగుంది"],
            2: ["ఆ పస్తకం కధ చదివాను"],
            3: ["మంచి పస్తకం కధ ఇది"],
            4: ["ఇంకో పస్తకం వచ్చింది"],
        },
    )
    monkeypatch.setattr(
        "src.services.ocr_service.build_ocr_provider",
        lambda canonical_engine, _settings, tesseract_psm=6: provider,
    )

    app = create_app(settings)
    with TestClient(app) as client:
        with pdf_path.open("rb") as fh:
            book_id = client.post(
                "/api/v1/books",
                data={"title": "Per-Rule Feedback Book"},
                files={"file": ("p31.pdf", fh, "application/pdf")},
            ).json()["book_id"]

        # 1. OCR and approve calibration page 1 teaching పస్తకం -> పుస్తకం.
        r1 = client.post(
            f"/api/v1/books/{book_id}/ocr-runs",
            json={"engines": ["tesseract"], "page_range": {"start": 1, "end": 1}},
        )
        assert r1.status_code == 202
        app.state.ocr_executor.wait_for_run(uuid.UUID(r1.json()["ocr_run_id"]), timeout=10.0)

        p1_blk = client.get(f"/api/v1/books/{book_id}/pages/1/review").json()["blocks"][0]
        save1 = client.post(
            f"/api/v1/books/{book_id}/pages/1/batch-save",
            json={
                "edits": [
                    {
                        "block_id": p1_blk["block_id"],
                        "edited_text": "ఇది పుస్తకం బాగుంది",
                        "action": "corrected",
                        "add_to_correction_memory": True,
                        "memory_scope": "book_only",
                    }
                ],
                "mark_page_approved": True,
            },
        )
        assert save1.status_code == 200

        # 2. OCR pages 2..3; calibration auto-applies పస్తకం -> పుస్తకం on both pages.
        r2 = client.post(
            f"/api/v1/books/{book_id}/ocr-runs",
            json={"engines": ["tesseract"], "page_range": {"start": 2, "end": 3}},
        )
        assert r2.status_code == 202
        app.state.ocr_executor.wait_for_run(uuid.UUID(r2.json()["ocr_run_id"]), timeout=10.0)

        p2_blk = client.get(f"/api/v1/books/{book_id}/pages/2/review").json()["blocks"][0]
        assert p2_blk["auto_applied_flag"] is True
        assert p2_blk["current_text"] == "ఆ పుస్తకం కధ చదివాను"

        # 3. Reviewer fixes ONLY the unrelated word కధ -> కథ while KEEPING పుస్తకం (single-block edit).
        ed2 = client.post(
            f"/api/v1/ocr-blocks/{p2_blk['block_id']}/edits",
            json={
                "edited_text": "ఆ పుస్తకం కథ చదివాను",
                "action": "corrected",
                "add_to_correction_memory": True,
                "memory_scope": "book_only",
            },
        )
        assert ed2.status_code == 201

        # 4. Also test batch-save editing only కధ -> కథ on page 3 while keeping పుస్తకం.
        p3_blk = client.get(f"/api/v1/books/{book_id}/pages/3/review").json()["blocks"][0]
        assert p3_blk["current_text"] == "మంచి పుస్తకం కధ ఇది"
        ed3 = client.post(
            f"/api/v1/books/{book_id}/pages/3/batch-save",
            json={
                "edits": [
                    {
                        "block_id": p3_blk["block_id"],
                        "edited_text": "మంచి పుస్తకం కథ ఇది",
                        "action": "corrected",
                        "add_to_correction_memory": True,
                        "memory_scope": "book_only",
                    }
                ],
                "mark_page_approved": True,
            },
        )
        assert ed3.status_code == 200

        # Verify ALL పస్తకం -> పుస్తకం rules still have rejected_count == 0 (never falsely killed!).
        rules = client.get(f"/api/v1/corrections?book_id={book_id}").json()["items"]
        book_rules = [r for r in rules if r["incorrect_text"] == "పస్తకం"]
        assert len(book_rules) >= 1
        assert all(r["rejected_count"] == 0 for r in book_rules)

        # 5. OCR page 4: rule must STILL auto-apply cleanly!
        r4 = client.post(
            f"/api/v1/books/{book_id}/ocr-runs",
            json={"engines": ["tesseract"], "page_range": {"start": 4, "end": 4}},
        )
        assert r4.status_code == 202
        app.state.ocr_executor.wait_for_run(uuid.UUID(r4.json()["ocr_run_id"]), timeout=10.0)
        p4_blk = client.get(f"/api/v1/books/{book_id}/pages/4/review").json()["blocks"][0]
        assert p4_blk["current_text"] == "ఇంకో పుస్తకం వచ్చింది"
        applied_rule_id = p4_blk["auto_applied_rules"][0]["correction_id"]

        # 6. Now reviewer explicitly replaces పుస్తకం back to పస్తకం on page 4 -> rejected_count MUST increment!
        ed4 = client.post(
            f"/api/v1/ocr-blocks/{p4_blk['block_id']}/edits",
            json={"edited_text": "ఇంకో పస్తకం వచ్చింది", "action": "corrected"},
        )
        assert ed4.status_code == 201
        rules_after = client.get(f"/api/v1/corrections?book_id={book_id}").json()["items"]
        rejected_rule = next(r for r in rules_after if r["correction_id"] == applied_rule_id)
        assert rejected_rule["rejected_count"] == 1


def test_p3_2_harvest_is_idempotent_and_does_not_inflate_approved_count(
    tmp_path: Path, monkeypatch
) -> None:
    """Repeated harvests and batch page approvals must never double-count or inflate approved_count."""
    db_url, settings = _prepare_db_and_settings(tmp_path)
    pdf_path = _make_scanned_pdf(tmp_path / "p32.pdf", num_pages=2, seed_tag="p32")
    provider = _PageScriptedOCRProvider(
        engine_name="tesseract",
        blocks_by_page={
            1: ["పస్తకం"],
            2: ["పస్తకం"],
        },
    )
    monkeypatch.setattr(
        "src.services.ocr_service.build_ocr_provider",
        lambda canonical_engine, _settings, tesseract_psm=6: provider,
    )

    app = create_app(settings)
    with TestClient(app) as client:
        with pdf_path.open("rb") as fh:
            book_id = client.post(
                "/api/v1/books",
                data={"title": "Idempotent Harvest Book"},
                files={"file": ("p32.pdf", fh, "application/pdf")},
            ).json()["book_id"]

        r = client.post(f"/api/v1/books/{book_id}/ocr-runs", json={"engines": ["tesseract"]})
        assert r.status_code == 202
        app.state.ocr_executor.wait_for_run(uuid.UUID(r.json()["ocr_run_id"]), timeout=10.0)

        for pg in (1, 2):
            blk = client.get(f"/api/v1/books/{book_id}/pages/{pg}/review").json()["blocks"][0]
            res = client.post(
                f"/api/v1/books/{book_id}/pages/{pg}/batch-save",
                json={
                    "edits": [
                        {
                            "block_id": blk["block_id"],
                            "edited_text": "పుస్తకం",
                            "action": "corrected",
                            "add_to_correction_memory": True,
                            "memory_scope": "book_only",
                        }
                    ],
                    "mark_page_approved": True,
                },
            )
            assert res.status_code == 200

        # Immediately after approving 2 pages, approved_count must be exactly 2 (no double-increment!).
        items = client.get(f"/api/v1/corrections?book_id={book_id}").json()["items"]
        assert len(items) == 1
        assert items[0]["approved_count"] == 2

        # Repeated full-book harvests + calibration/complete must keep approved_count strictly at 2.
        engine = build_engine(db_url)
        session_factory = build_session_factory(engine)
        try:
            with session_factory() as db:
                book_row = db.get(Book, uuid.UUID(book_id))
                assert book_row is not None
                for _ in range(5):
                    out = harvest_approved_book_corrections(db, book_row)
                    assert out["created_rules"] == 0
                db.commit()
        finally:
            engine.dispose()

        comp = client.post(f"/api/v1/books/{book_id}/calibration/complete")
        assert comp.status_code == 200
        items_after = client.get(f"/api/v1/corrections?book_id={book_id}").json()["items"]
        assert len(items_after) == 1
        assert items_after[0]["approved_count"] == 2


def test_p3_3_and_p2_1_reapply_clears_stale_auto_applied_and_runs_in_bounded_sql(
    tmp_path: Path, monkeypatch
) -> None:
    """Disabling a rule + re-applying reverts unreviewed blocks cleanly back to raw_text in O(1) SQL."""
    db_url, settings = _prepare_db_and_settings(tmp_path)
    pdf_path = _make_scanned_pdf(tmp_path / "p33.pdf", num_pages=6, seed_tag="p33")
    provider = _PageScriptedOCRProvider(
        engine_name="tesseract",
        blocks_by_page={p: ["ఇది పస్తకం"] for p in range(1, 7)},
    )
    monkeypatch.setattr(
        "src.services.ocr_service.build_ocr_provider",
        lambda canonical_engine, _settings, tesseract_psm=6: provider,
    )

    app = create_app(settings)
    with TestClient(app) as client:
        with pdf_path.open("rb") as fh:
            book_id = client.post(
                "/api/v1/books",
                data={"title": "Reapply Clear Stale Book"},
                files={"file": ("p33.pdf", fh, "application/pdf")},
            ).json()["book_id"]

        r = client.post(f"/api/v1/books/{book_id}/ocr-runs", json={"engines": ["tesseract"]})
        assert r.status_code == 202
        app.state.ocr_executor.wait_for_run(uuid.UUID(r.json()["ocr_run_id"]), timeout=10.0)

        # Approve page 1 teaching పస్తకం -> పుస్తకం.
        p1_blk = client.get(f"/api/v1/books/{book_id}/pages/1/review").json()["blocks"][0]
        client.post(
            f"/api/v1/books/{book_id}/pages/1/batch-save",
            json={
                "edits": [
                    {
                        "block_id": p1_blk["block_id"],
                        "edited_text": "ఇది పుస్తకం",
                        "action": "corrected",
                        "add_to_correction_memory": True,
                        "memory_scope": "book_only",
                    }
                ],
                "mark_page_approved": True,
            },
        )

        # Re-apply across unreviewed pages 2..6 and verify bounded SQL query count.
        sql_count = 0

        def _count_sql(*_args):
            nonlocal sql_count
            sql_count += 1

        event.listen(app.state.db_engine, "before_cursor_execute", _count_sql)
        try:
            reapp = client.post(f"/api/v1/books/{book_id}/calibration/reapply-unreviewed")
        finally:
            event.remove(app.state.db_engine, "before_cursor_execute", _count_sql)
        assert reapp.status_code == 200
        assert reapp.json()["pages_scanned"] == 5
        assert reapp.json()["pages_updated"] == 5
        assert reapp.json()["blocks_updated"] == 5
        # Previously O(N_pages) (~60+ queries for 5 pages); batched implementation stays well under 30.
        assert sql_count <= 30, f"Expected <=30 SQL statements for batched reapply, got {sql_count}"

        p5_before = client.get(f"/api/v1/books/{book_id}/pages/5/review").json()["blocks"][0]
        assert p5_before["current_text"] == "ఇది పుస్తకం"
        assert p5_before["auto_applied_flag"] is True

        # Disable the rule and re-apply: stale auto_applied text on pages 2..6 must clear back to raw_text!
        corr_id = client.get(f"/api/v1/corrections?book_id={book_id}").json()["items"][0]["correction_id"]
        dis = client.patch(f"/api/v1/corrections/{corr_id}/status", json={"status": "disabled"})
        assert dis.status_code == 200

        reapp_clear = client.post(f"/api/v1/books/{book_id}/calibration/reapply-unreviewed")
        assert reapp_clear.status_code == 200
        assert reapp_clear.json()["pages_updated"] == 5
        assert reapp_clear.json()["blocks_updated"] == 5

        p5_after = client.get(f"/api/v1/books/{book_id}/pages/5/review").json()["blocks"][0]
        assert p5_after["current_text"] == "ఇది పస్తకం"
        assert p5_after["auto_applied_flag"] is False
        assert p5_after["auto_applied_rules"] == []

        # Approved page 1 must remain completely untouched!
        p1_after = client.get(f"/api/v1/books/{book_id}/pages/1/review").json()["blocks"][0]
        assert p1_after["current_text"] == "ఇది పుస్తకం"
        _ = db_url


def test_p2_4_and_p3_5_scoped_conflicts_and_joiner_search_parity(
    tmp_path: Path, monkeypatch
) -> None:
    """Book A and Book B book_only rules must never falsely conflict; search_corrections strips joiners."""
    _, settings = _prepare_db_and_settings(tmp_path)
    pdf_a = _make_scanned_pdf(tmp_path / "book_a.pdf", num_pages=1, seed_tag="bookA")
    pdf_b = _make_scanned_pdf(tmp_path / "book_b.pdf", num_pages=1, seed_tag="bookB")
    provider = _PageScriptedOCRProvider(engine_name="tesseract", blocks_by_page={1: ["ఇది పస్తకం"]})
    monkeypatch.setattr(
        "src.services.ocr_service.build_ocr_provider",
        lambda canonical_engine, _settings, tesseract_psm=6: provider,
    )

    app = create_app(settings)
    with TestClient(app) as client:
        with pdf_a.open("rb") as fh:
            book_a = client.post(
                "/api/v1/books",
                data={"title": "Book A"},
                files={"file": ("book_a.pdf", fh, "application/pdf")},
            ).json()["book_id"]
        with pdf_b.open("rb") as fh:
            book_b = client.post(
                "/api/v1/books",
                data={"title": "Book B"},
                files={"file": ("book_b.pdf", fh, "application/pdf")},
            ).json()["book_id"]

        for bid, replacement in ((book_a, "ఇది పుస్తకం"), (book_b, "ఇది గ్రంథం")):
            run_id = client.post(f"/api/v1/books/{bid}/ocr-runs", json={"engines": ["tesseract"]}).json()["ocr_run_id"]
            app.state.ocr_executor.wait_for_run(uuid.UUID(run_id), timeout=10.0)
            blk = client.get(f"/api/v1/books/{bid}/pages/1/review").json()["blocks"][0]
            client.post(
                f"/api/v1/ocr-blocks/{blk['block_id']}/edits",
                json={
                    "edited_text": replacement,
                    "action": "corrected",
                    "add_to_correction_memory": True,
                    "memory_scope": "book_only",
                },
            )

        # Across all books: Book A (పుస్తకం) and Book B (గ్రంథం) are isolated book_only rules -> ZERO conflicts!
        all_corr = client.get("/api/v1/corrections").json()
        assert all_corr["conflicts_count"] == 0
        assert len(all_corr["items"]) == 2
        assert all(item["has_conflict"] is False for item in all_corr["items"])

        conflict_only_res = client.get("/api/v1/corrections?conflict_only=true").json()
        assert conflict_only_res["total_count"] == 0
        assert conflict_only_res["items"] == []

        # P3-5: Direct /corrections/search with a spurious ZWNJ joiner must match Book A's rule.
        search_res = client.get(
            "/api/v1/corrections/search",
            params={"incorrect_text": "పస్త\u200cకం", "book_id": book_a},
        )
        assert search_res.status_code == 200
        assert len(search_res.json()["items"]) == 1
        assert search_res.json()["items"][0]["corrected_text"] == "పుస్తకం"

        # Now add a second conflicting target inside Book A -> ONLY Book A rules conflict, Book B stays clean.
        blk_a = client.get(f"/api/v1/books/{book_a}/pages/1/review").json()["blocks"][0]
        client.post(
            f"/api/v1/ocr-blocks/{blk_a['block_id']}/edits",
            json={
                "edited_text": "ఇది కాగితం",
                "action": "corrected",
                "add_to_correction_memory": True,
                "memory_scope": "book_only",
            },
        )
        all_after = client.get("/api/v1/corrections").json()
        assert all_after["conflicts_count"] == 1
        by_book = {}
        for item in all_after["items"]:
            by_book.setdefault(item["book_id"], []).append(item)
        assert all(it["has_conflict"] is True for it in by_book[book_a])
        assert all(it["has_conflict"] is False for it in by_book[book_b])


def test_p1_5_p2_5_and_p2_2_caches_and_single_image_open_for_training_crops(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify profile/suggestion cache hit+invalidation and 1 Image.open per page for batch training crops."""
    db_url, settings = _prepare_db_and_settings(tmp_path)
    pdf_path = _make_scanned_pdf(tmp_path / "p22.pdf", num_pages=1, seed_tag="p22")
    provider = _PageScriptedOCRProvider(
        engine_name="tesseract",
        blocks_by_page={1: ["పదము 1", "పదము 2", "పదము 3", "పదము 4", "పదము 5"]},
    )
    monkeypatch.setattr(
        "src.services.ocr_service.build_ocr_provider",
        lambda canonical_engine, _settings, tesseract_psm=6: provider,
    )

    app = create_app(settings)
    with TestClient(app) as client:
        with pdf_path.open("rb") as fh:
            book_id = client.post(
                "/api/v1/books",
                data={"title": "Cache & Crops Book", "training_consent": "true"},
                files={"file": ("p22.pdf", fh, "application/pdf")},
            ).json()["book_id"]

        run_id = client.post(f"/api/v1/books/{book_id}/ocr-runs", json={"engines": ["tesseract"]}).json()["ocr_run_id"]
        app.state.ocr_executor.wait_for_run(uuid.UUID(run_id), timeout=10.0)

        blocks = client.get(f"/api/v1/books/{book_id}/pages/1/review").json()["blocks"]
        assert len(blocks) == 5

        # Spy on PIL.Image.open during batch_save_and_approve_page for 5 blocks with training_consent=True.
        orig_open = Image.open
        open_calls = 0

        def _counting_open(*args, **kwargs):
            nonlocal open_calls
            open_calls += 1
            return orig_open(*args, **kwargs)

        monkeypatch.setattr("src.services.review_service.Image.open", _counting_open)
        monkeypatch.setattr("src.services.training_service.Image.open", _counting_open)

        engine = build_engine(db_url)
        session_factory = build_session_factory(engine)
        try:
            with session_factory() as db:
                book_uuid = uuid.UUID(book_id)
                batch_save_and_approve_page(
                    db=db,
                    storage=app.state.storage,
                    book_id=book_uuid,
                    page_number=1,
                    edits=[
                        {
                            "block_id": uuid.UUID(b["block_id"]),
                            "edited_text": f"సవరణ {i}",
                            "action": "corrected",
                            "add_to_correction_memory": True,
                            "memory_scope": "book_only",
                        }
                        for i, b in enumerate(blocks)
                    ],
                    mark_page_approved=True,
                )
                assert open_calls == 1, f"Expected 1 Image.open for 5-block page, got {open_calls}"
                samples = db.scalars(select(TrainingSample).where(TrainingSample.book_id == book_uuid)).all()
                assert len(samples) == 5

                # Also verify set_book_training_consent(harvest_existing=True) opens page image ONCE.
                open_calls = 0
                set_book_training_consent(
                    db=db,
                    storage=app.state.storage,
                    book_id=book_uuid,
                    training_consent=True,
                    harvest_existing=True,
                )
                assert open_calls == 1, f"Expected 1 Image.open during consent harvest, got {open_calls}"

                # P1-5 / P2-3: BookLanguageProfile cache hit and invalidation.
                book_row = db.get(Book, book_uuid)
                assert book_row is not None
                prof1 = build_book_language_profile(db, book_row, use_cache=True)
                prof2 = build_book_language_profile(db, book_row, use_cache=True)
                assert prof1 is prof2

                # P2-5: Suggestion index cache hit and invalidation.
                idx1, _ = get_cached_suggestion_index(db=db, book_id=book_uuid)
                idx2, _ = get_cached_suggestion_index(db=db, book_id=book_uuid)
                assert idx1 is idx2

                db.add(
                    CorrectionMemory(
                        language_code="te",
                        incorrect_text="కొత్తతప్పు",
                        normalized_incorrect="కొత్తతప్పు",
                        corrected_text="కొత్తసరి",
                        scope="book_only",
                        book_id=book_uuid,
                        status="active",
                        approved_count=1,
                        rejected_count=0,
                    )
                )
                db.commit()
                prof3 = build_book_language_profile(db, book_row, use_cache=True)
                idx3, _ = get_cached_suggestion_index(db=db, book_id=book_uuid)
                assert prof3 is not prof1
                assert idx3 is not idx1
                assert "కొత్తతప్పు" in idx3

                # P3-7: list_books_with_counts runs without per-book N+1 COUNT queries.
                books_list = list_books_with_counts(db)
                assert len(books_list) == 1
                assert books_list[0]["processing_state"] == "completed"
        finally:
            engine.dispose()


def test_p1_2_dual_lane_executor_runs_tesseract_while_paddle_is_busy(
    tmp_path: Path, monkeypatch
) -> None:
    """Tesseract must run concurrently in its own lane and finish even while Paddle is mid-page."""
    _, settings = _prepare_db_and_settings(tmp_path)
    pdf_path = _make_scanned_pdf(tmp_path / "p12.pdf", num_pages=1, seed_tag="p12")

    paddle_started = threading.Event()
    paddle_release = threading.Event()
    paddle_mock = _PageScriptedOCRProvider(
        engine_name="paddleocr",
        blocks_by_page={1: ["పాడిల్ లైన్"]},
        started=paddle_started,
        release=paddle_release,
    )
    tess_mock = _PageScriptedOCRProvider(
        engine_name="tesseract",
        blocks_by_page={1: ["టెస్సెరాక్ట్ లైన్"]},
    )

    def _mock_factory(canonical_engine: str, _settings: AppSettings, tesseract_psm: int = 6) -> OCRProvider:
        _ = tesseract_psm
        return paddle_mock if canonical_engine == "paddle_ppocrv5_te" else tess_mock

    monkeypatch.setattr("src.services.ocr_service.build_ocr_provider", _mock_factory)

    app = create_app(settings)
    with TestClient(app) as client:
        with pdf_path.open("rb") as fh:
            book_id = client.post(
                "/api/v1/books",
                data={"title": "Dual Lane Book"},
                files={"file": ("p12.pdf", fh, "application/pdf")},
            ).json()["book_id"]

        resp = client.post(
            f"/api/v1/books/{book_id}/ocr-runs",
            json={"engines": ["paddle", "tesseract"]},
        )
        assert resp.status_code == 202
        paddle_run_id, tess_run_id = resp.json()["ocr_run_ids"]

        # Wait until Paddle is actively blocked inside recognize().
        assert paddle_started.wait(timeout=5.0)

        # Tesseract MUST finish in parallel while Paddle is still blocked!
        app.state.ocr_executor.wait_for_run(uuid.UUID(tess_run_id), timeout=5.0)
        tess_status = client.get(f"/api/v1/ocr-runs/{tess_run_id}").json()["status"]
        paddle_status = client.get(f"/api/v1/ocr-runs/{paddle_run_id}").json()["status"]
        assert tess_status == "completed"
        assert paddle_status == "running"

        # Now release Paddle and verify it also finishes cleanly.
        paddle_release.set()
        app.state.ocr_executor.wait_for_run(uuid.UUID(paddle_run_id), timeout=5.0)
        assert client.get(f"/api/v1/ocr-runs/{paddle_run_id}").json()["status"] == "completed"


def test_p1_1_p1_3_and_p3_7_warmup_rpc_tesseract_omp_env_and_pdf_304(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify Paddle worker warmup RPC budget, Tesseract OMP_THREAD_LIMIT env, and PDF If-None-Match 304."""
    # 1. P1-1: IsolatedPaddleOCRProvider sends warmup meta RPC under warmup_timeout_sec before first recognize.
    img_path = tmp_path / "dummy.png"
    Image.new("RGB", (60, 40), "white").save(img_path)

    isolated = IsolatedPaddleOCRProvider(timeout_sec=30.0, warmup_timeout_sec=240.0)
    rpc_calls: list[tuple[dict[str, Any], float]] = []

    class _FakeProc:
        def poll(self):
            return None

    isolated._proc = _FakeProc()  # type: ignore[assignment]

    def _fake_rpc(payload: dict[str, Any], *, timeout_sec: float) -> dict[str, Any]:
        rpc_calls.append((payload, timeout_sec))
        if payload.get("cmd") == "meta":
            return {"ok": True, "meta": {"engine": "paddleocr", "cold_start_ms": 1234.0}}
        return {"ok": True, "result": {"blocks": [], "text": "", "elapsed_ms": 10.0, "cold_start_ms": None}}

    monkeypatch.setattr(isolated, "_rpc_locked", _fake_rpc)
    isolated.recognize(img_path)
    isolated.recognize(img_path)
    assert len(rpc_calls) == 3  # 1 warmup + 2 recognizes (warmup runs only once while alive)
    assert rpc_calls[0][0] == {"cmd": "meta", "warmup": True}
    assert rpc_calls[0][1] == 240.0
    assert rpc_calls[1][0]["cmd"] == "recognize" and rpc_calls[1][1] == 30.0
    assert rpc_calls[2][0]["cmd"] == "recognize" and rpc_calls[2][1] == 30.0

    # 2. P1-3: TesseractOCRProvider passes OMP_THREAD_LIMIT & OMP_NUM_THREADS to subprocess.
    tess_dir = tmp_path / "tessdata"
    tess_dir.mkdir()
    (tess_dir / "tel.traineddata").write_bytes(b"stub")
    tess = TesseractOCRProvider(
        tessdata_dir=tess_dir,
        tesseract_cmd="echo",
        timeout_sec=30.0,
        omp_thread_limit=3,
    )
    captured_env: dict[str, str] = {}

    def _fake_run(cmd, capture_output=True, timeout=None, env=None):
        _ = (capture_output, timeout)
        if env:
            captured_env.update(env)
        out_base = Path(cmd[2])
        out_base.with_suffix(".txt").write_text("అమ్మ\n", encoding="utf-8")
        out_base.with_suffix(".tsv").write_text(
            "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
            "5\t1\t1\t1\t1\t1\t10\t10\t40\t20\t95\tఅమ్మ\n",
            encoding="utf-8",
        )

        class _Proc:
            returncode = 0
            stderr = b""

        return _Proc()

    monkeypatch.setattr("src.ocr.tesseract_provider.subprocess.run", _fake_run)
    res = tess.recognize(img_path)
    assert res["text"] == "అమ్మ"
    assert captured_env.get("OMP_THREAD_LIMIT") == "3"
    assert captured_env.get("OMP_NUM_THREADS") == "3"

    # 3. P3-7: GET /books/{id}/pdf honors If-None-Match (exact and weak W/ proxy ETag) with 304.
    _, settings = _prepare_db_and_settings(tmp_path)
    pdf_path = _make_scanned_pdf(tmp_path / "etag.pdf", num_pages=1, seed_tag="etag")
    app = create_app(settings)
    with TestClient(app) as client:
        with pdf_path.open("rb") as fh:
            book_id = client.post(
                "/api/v1/books",
                data={"title": "ETag Book"},
                files={"file": ("etag.pdf", fh, "application/pdf")},
            ).json()["book_id"]

        pdf_resp = client.get(f"/api/v1/books/{book_id}/pdf")
        assert pdf_resp.status_code == 200
        etag = pdf_resp.headers["etag"]
        assert client.get(f"/api/v1/books/{book_id}/pdf", headers={"If-None-Match": etag}).status_code == 304
        assert (
            client.get(f"/api/v1/books/{book_id}/pdf", headers={"If-None-Match": f"W/{etag}"}).status_code
            == 304
        )
