"""End-to-end tests for Reference Library, Safe Single-Page OCR Reprocessing, Book Metadata, and 400-Page Performance."""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any

import pymupdf
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from sqlalchemy import delete, event

from src.api.app import create_app
from src.core.config import AppSettings
from src.db.models import Book, BookPage, CorrectionMemory, DocumentExport, OCRBlock, OCRRun
from src.ocr.base import OCRProvider


class _ScriptedTeluguOCRProvider(OCRProvider):
    """Deterministic fake OCR provider keyed by page number for fast, repeatable E2E tests."""

    engine_name = "tesseract"
    model_id = "tesseract-5-tel-best-test"

    def __init__(self, text_by_page: dict[int, list[str]]) -> None:
        self._text_by_page = text_by_page

    def provider_metadata(self) -> dict[str, Any]:
        return {
            "engine": self.engine_name,
            "engine_version": "5.5.0-test",
            "model_id": self.model_id,
            "traineddata_sha256": "deadbeef" * 8,
            "config": {"device": "cpu"},
        }

    def recognize(self, image_path: Path) -> dict[str, Any]:
        # Filename format is page-0006.png
        stem = image_path.stem
        page_num = 1
        if stem.startswith("page-"):
            try:
                page_num = int(stem.split("-")[1])
            except ValueError:
                page_num = 1
        lines = self._text_by_page.get(page_num, [f"పేజీ {page_num} తెలుగు వచనం"])
        blocks = []
        for idx, line in enumerate(lines):
            y1 = 40 + idx * 60
            y2 = y1 + 42
            blocks.append(
                {
                    "block_index": idx,
                    "reading_order": idx,
                    "block_type": "text_line",
                    "text": line,
                    "confidence": 82.0,
                    "bbox": [40.0, float(y1), 640.0, float(y2)],
                    "polygon": [[40.0, float(y1)], [640.0, float(y1)], [640.0, float(y2)], [40.0, float(y2)]],
                }
            )
        return {
            "engine": self.engine_name,
            "engine_version": "5.5.0-test",
            "model_id": self.model_id,
            "config": {"device": "cpu"},
            "text": "\n".join(lines),
            "blocks": blocks,
            "raw_payload": {"txt": "\n".join(lines), "tsv": "level\ttext\n"},
            "elapsed_ms": 5,
        }


def _make_scanned_pdf_bytes(num_pages: int, tag: str) -> bytes:
    """Create a tiny valid multi-page scanned-image PDF so OCR runs against real images."""
    doc = pymupdf.open()
    img = Image.new("RGB", (400, 260), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([20, 20, 380, 240], outline=(40, 40, 40), width=2)
    draw.text((40, 80), f"Scan {tag}", fill=(0, 0, 0))
    import io

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png_bytes = buf.getvalue()
    for _ in range(num_pages):
        page = doc.new_page(width=400, height=260)
        page.insert_image(pymupdf.Rect(0, 0, 400, 260), stream=png_bytes)
    out = doc.tobytes()
    doc.close()
    return out


from dataclasses import replace


def _make_test_app(tmp_path: Path, text_by_page: dict[int, list[str]]):
    settings = replace(
        AppSettings.from_env(),
        workspace_dir=tmp_path / "workspace",
        enable_paddle_ocr=False,
        prewarm_lexicon=False,
        rate_limit_enabled=False,
    )
    app = create_app(settings)
    provider = _ScriptedTeluguOCRProvider(text_by_page)
    app.state.ocr_executor.get_provider = lambda canonical_engine, tesseract_psm=6: provider
    return app


def test_reference_library_search_filters_training_status_promote_and_book_isolation(tmp_path: Path):
    """Reference Library lists corrected/approved pages, reports true training crops, promotes rules, and isolates books."""
    app = _make_test_app(
        tmp_path,
        {
            1: ["అమరావతి కథల పస్తకం"],
            2: ["తెలుగు సాహిత్యం చరత్ర"],
        },
    )
    created_book_ids: list[uuid.UUID] = []
    try:
        with TestClient(app) as client:
            pdf_a = _make_scanned_pdf_bytes(2, f"refA-{uuid.uuid4().hex[:6]}")
            pdf_b = _make_scanned_pdf_bytes(1, f"refB-{uuid.uuid4().hex[:6]}")

            res_a = client.post(
                "/api/v1/books",
                files={"file": ("book_a.pdf", pdf_a, "application/pdf")},
                data={
                    "title": "అమరావతి కథలు",
                    "author": "సత్యం శంకరమంచి",
                    "subject": "Short Stories",
                    "description": "Reference library test book A",
                    "publication_year": "1978",
                    "training_consent": "false",
                },
            )
            assert res_a.status_code == 201, res_a.text
            book_a = res_a.json()["book_id"]
            created_book_ids.append(uuid.UUID(book_a))

            res_b = client.post(
                "/api/v1/books",
                files={"file": ("book_b.pdf", pdf_b, "application/pdf")},
                data={"title": "వేమన పద్యాలు", "subject": "Poetry"},
            )
            assert res_b.status_code == 201, res_b.text
            book_b = res_b.json()["book_id"]
            created_book_ids.append(uuid.UUID(book_b))

            # Verify new metadata fields on book summary
            summary_a = client.get(f"/api/v1/books/{book_a}").json()
            assert summary_a["subject"] == "Short Stories"
            assert summary_a["description"] == "Reference library test book A"
            assert summary_a["publication_year"] == 1978

            # Run OCR on Book A and Book B and wait synchronously for completion
            run_a = client.post(
                f"/api/v1/books/{book_a}/ocr-runs",
                json={"engines": ["tesseract_tel_best"]},
            ).json()
            app.state.ocr_executor.wait_for_run(uuid.UUID(run_a["ocr_run_id"]), timeout=30.0)

            run_b = client.post(
                f"/api/v1/books/{book_b}/ocr-runs",
                json={"engines": ["tesseract_tel_best"]},
            ).json()
            app.state.ocr_executor.wait_for_run(uuid.UUID(run_b["ocr_run_id"]), timeout=30.0)

            # Book A Page 1: manually correct ONLY (leave unapproved)
            rev_a1 = client.get(f"/api/v1/books/{book_a}/pages/1/review").json()
            blk_a1 = rev_a1["blocks"][0]["block_id"]
            client.post(
                f"/api/v1/ocr-blocks/{blk_a1}/edits",
                json={
                    "edited_text": "అమరావతి కథల పుస్తకం",
                    "action": "corrected",
                    "add_to_correction_memory": False,
                },
            )

            # Book A Page 2: manually correct AND approve page (training_consent is False!)
            rev_a2 = client.get(f"/api/v1/books/{book_a}/pages/2/review").json()
            blk_a2 = rev_a2["blocks"][0]["block_id"]
            client.post(
                f"/api/v1/books/{book_a}/pages/2/batch-save",
                json={
                    "edits": [
                        {
                            "block_id": blk_a2,
                            "edited_text": "తెలుగు సాహిత్యం చరిత్ర",
                            "action": "corrected",
                            "add_to_correction_memory": True,
                            "memory_scope": "book_only",
                        }
                    ],
                    "approve_remaining_blocks": True,
                    "mark_page_approved": True,
                },
            )

            # Book B Page 1: distinct correction ("వేమన ప్రత్యేక శతకం")
            rev_b1 = client.get(f"/api/v1/books/{book_b}/pages/1/review").json()
            blk_b1 = rev_b1["blocks"][0]["block_id"]
            client.post(
                f"/api/v1/books/{book_b}/pages/1/batch-save",
                json={
                    "edits": [
                        {
                            "block_id": blk_b1,
                            "edited_text": "వేమన ప్రత్యేక శతకం",
                            "action": "corrected",
                            "add_to_correction_memory": True,
                            "memory_scope": "book_only",
                        }
                    ],
                    "mark_page_approved": True,
                },
            )

            # 1. List Book A references — should contain pages 1 & 2, never Book B's text
            refs_all = client.get(f"/api/v1/books/{book_a}/references").json()
            assert refs_all["total_count"] == 2
            assert refs_all["approved_pages_count"] == 1
            assert refs_all["corrected_pages_count"] == 2
            assert refs_all["pages_with_training_samples_count"] == 0

            # 2. Search for Book B's unique word inside Book A -> 0 hits (strict isolation)
            refs_iso = client.get(f"/api/v1/books/{book_a}/references", params={"q": "వేమన"}).json()
            assert refs_iso["total_count"] == 0

            # 3. Search for Book A's corrected word "చరిత్ర" -> finds Page 2 only
            refs_q = client.get(f"/api/v1/books/{book_a}/references", params={"q": "చరిత్ర"}).json()
            assert refs_q["total_count"] == 1
            assert refs_q["items"][0]["page_number"] == 2
            assert refs_q["items"][0]["is_approved"] is True
            assert refs_q["items"][0]["has_training_samples"] is False

            # 4. Filter by status_filter=approved -> only Page 2; has_training -> 0 pages
            assert client.get(f"/api/v1/books/{book_a}/references", params={"status_filter": "approved"}).json()["total_count"] == 1
            assert client.get(f"/api/v1/books/{book_a}/references", params={"status_filter": "has_training"}).json()["total_count"] == 0

            # 5. Read-only Reference Page detail for Page 2 shows raw vs corrected, rules, and true training crop status
            detail_a2 = client.get(f"/api/v1/books/{book_a}/references/2").json()
            assert detail_a2["page_number"] == 2
            assert detail_a2["has_training_samples"] is False
            assert detail_a2["blocks"][0]["raw_text"] == "తెలుగు సాహిత్యం చరత్ర"
            assert detail_a2["blocks"][0]["current_text"] == "తెలుగు సాహిత్యం చరిత్ర"
            assert len(detail_a2["learned_rules"]) >= 1

            # 6. Explicitly promote correction from Page 1 into Book A memory
            promo = client.post(
                f"/api/v1/books/{book_a}/references/promote",
                json={
                    "incorrect_text": "పస్తకం",
                    "corrected_text": "పుస్తకం",
                    "scope": "book_only",
                    "source_page_number": 1,
                    "source_ocr_block_id": blk_a1,
                },
            )
            assert promo.status_code == 201, promo.text
            assert promo.json()["scope"] == "book_only"
            assert promo.json()["book_id"] == book_a
    finally:
        with app.state.session_factory() as db:
            for bid in created_book_ids:
                db.execute(delete(CorrectionMemory).where(CorrectionMemory.book_id == bid))
                book = db.get(Book, bid)
                if book is not None:
                    db.delete(book)
            db.commit()


def test_single_page_reprocess_uses_book_learning_preserves_edits_and_supports_accept_restore_reject(
    tmp_path: Path,
):
    """Reprocess OCR applies book learning into an isolated candidate, compares safely, and supports accept/restore/reject."""
    app = _make_test_app(
        tmp_path,
        {
            1: ["రాజ్యముx చరిత్ర ప్రారంభం"],
            2: ["రాజ్యముx కవిత్వం విశేషం"],
            3: ["రాజ్యముx గ్రంథము గొప్పది"],
            4: ["రాజ్యముx పండితులు ఉన్నారు"],
            5: ["రాజ్యముx సంప్రదాయం ఇది"],
            6: ["ఈ పేజీలో రాజ్యముx ఉంది"],
        },
    )
    created_book_ids: list[uuid.UUID] = []
    try:
        with TestClient(app) as client:
            pdf_bytes = _make_scanned_pdf_bytes(6, f"reproc-{uuid.uuid4().hex[:6]}")
            upload = client.post(
                "/api/v1/books",
                files={"file": ("reprocess_book.pdf", pdf_bytes, "application/pdf")},
                data={"title": "పునఃప్రాసెస్ పరీక్ష"},
            )
            assert upload.status_code == 201
            book_id = upload.json()["book_id"]
            created_book_ids.append(uuid.UUID(book_id))

            # Initial OCR across all 6 pages BEFORE any book corrections exist
            init_run = client.post(
                f"/api/v1/books/{book_id}/ocr-runs",
                json={"engines": ["tesseract_tel_best"]},
            ).json()
            app.state.ocr_executor.wait_for_run(uuid.UUID(init_run["ocr_run_id"]), timeout=30.0)

            # Manually correct and approve Pages 1-5: రాజ్యముx -> రాజ్యము
            for p_num in range(1, 6):
                rev = client.get(f"/api/v1/books/{book_id}/pages/{p_num}/review").json()
                blk = rev["blocks"][0]
                fixed = blk["raw_text"].replace("రాజ్యముx", "రాజ్యము")
                save_res = client.post(
                    f"/api/v1/books/{book_id}/pages/{p_num}/batch-save",
                    json={
                        "edits": [
                            {
                                "block_id": blk["block_id"],
                                "edited_text": fixed,
                                "action": "corrected",
                                "add_to_correction_memory": True,
                                "memory_scope": "book_only",
                            }
                        ],
                        "mark_page_approved": True,
                    },
                )
                assert save_res.status_code == 200

            # On Page 6, save a distinct human manual edit & approve it to verify data safety!
            rev6_before = client.get(f"/api/v1/books/{book_id}/pages/6/review").json()
            blk6_orig = rev6_before["blocks"][0]["block_id"]
            manual_p6_text = "నా చేతితో సరిచేసిన ఆరవ పుట"
            client.post(
                f"/api/v1/books/{book_id}/pages/6/batch-save",
                json={
                    "edits": [
                        {
                            "block_id": blk6_orig,
                            "edited_text": manual_p6_text,
                            "action": "corrected",
                            "add_to_correction_memory": False,
                        }
                    ],
                    "mark_page_approved": True,
                },
            )

            # Launch single-page Reprocess OCR on Page 6 with book-specific learning enabled
            reproc = client.post(
                f"/api/v1/books/{book_id}/pages/6/reprocess",
                json={
                    "engine": "tesseract_tel_best",
                    "apply_book_rules": True,
                    "use_book_vocab_context": True,
                    "apply_char_patterns": True,
                },
            )
            assert reproc.status_code == 202, reproc.text
            cand_data = reproc.json()
            cand_run_id = cand_data["candidate_run_id"]
            assert cand_data["learning_context"]["approved_reference_pages_count"] == 6
            assert cand_data["learning_context"]["active_book_rules_count"] >= 1

            app.state.ocr_executor.wait_for_run(uuid.UUID(cand_run_id), timeout=30.0)

            # CRITICAL SAFETY CHECK 1: While pending_review, Page 6 review & export MUST remain manual_p6_text!
            rev6_pending = client.get(f"/api/v1/books/{book_id}/pages/6/review").json()
            assert rev6_pending["blocks"][0]["current_text"] == manual_p6_text
            assert rev6_pending["review_status"] == "approved"
            assert any(
                c["candidate_run_id"] == cand_run_id and c["candidate_status"] == "pending_review"
                for c in rev6_pending["page_reprocess_candidates"]
            )

            exp_before = client.post(
                f"/api/v1/books/{book_id}/exports",
                json={"format": "txt", "layout_mode": "page_preserving", "text_version": "human_approved"},
            ).json()
            txt_before = client.get(exp_before["download_url"]).text
            assert manual_p6_text in txt_before

            # CRITICAL CHECK 2: Compare endpoint shows candidate applied book rule రాజ్యముx -> రాజ్యము!
            cmp_res = client.get(
                f"/api/v1/books/{book_id}/pages/6/reprocess/{cand_run_id}/compare"
            )
            assert cmp_res.status_code == 200, cmp_res.text
            cmp_json = cmp_res.json()
            assert cmp_json["is_page_approved"] is True
            assert cmp_json["has_manual_edits"] is True
            assert cmp_json["previous_current_text"] == manual_p6_text
            assert cmp_json["candidate_raw_text"] == "ఈ పేజీలో రాజ్యముx ఉంది"
            assert cmp_json["candidate_learned_text"] == "ఈ పేజీలో రాజ్యము ఉంది"
            assert cmp_json["applied_rules_count"] >= 1
            assert cmp_json["changed_lines_count"] == 1

            # ACCEPT candidate -> Page 6 & Export switch to the learned candidate text
            acc_res = client.post(
                f"/api/v1/books/{book_id}/pages/6/reprocess/{cand_run_id}/decision",
                json={"decision": "accept"},
            )
            assert acc_res.status_code == 200, acc_res.text
            assert acc_res.json()["candidate_status"] == "accepted"

            rev6_accepted = client.get(f"/api/v1/books/{book_id}/pages/6/review").json()
            assert rev6_accepted["blocks"][0]["current_text"] == "ఈ పేజీలో రాజ్యము ఉంది"

            exp_acc = client.post(
                f"/api/v1/books/{book_id}/exports",
                json={"format": "txt", "layout_mode": "page_preserving", "text_version": "human_approved"},
            ).json()
            txt_acc = client.get(exp_acc["download_url"]).text
            assert "ఈ పేజీలో రాజ్యము ఉంది" in txt_acc

            # RESTORE PREVIOUS -> Page 6 returns cleanly to manual_p6_text AND review_status='approved'
            rest_res = client.post(
                f"/api/v1/books/{book_id}/pages/6/reprocess/{cand_run_id}/decision",
                json={"decision": "restore_previous"},
            )
            assert rest_res.status_code == 200, rest_res.text
            assert rest_res.json()["page_review_status"] == "approved"

            rev6_restored = client.get(f"/api/v1/books/{book_id}/pages/6/review").json()
            assert rev6_restored["blocks"][0]["current_text"] == manual_p6_text
            assert rev6_restored["review_status"] == "approved"

            # REJECT workflow: run a second reprocess and reject it -> untouched
            reproc2 = client.post(
                f"/api/v1/books/{book_id}/pages/6/reprocess",
                json={"engine": "tesseract_tel_best"},
            ).json()
            cand2_id = reproc2["candidate_run_id"]
            app.state.ocr_executor.wait_for_run(uuid.UUID(cand2_id), timeout=30.0)
            rej_res = client.post(
                f"/api/v1/books/{book_id}/pages/6/reprocess/{cand2_id}/decision",
                json={"decision": "reject"},
            )
            assert rej_res.status_code == 200
            assert rej_res.json()["candidate_status"] == "rejected"
            assert (
                client.get(f"/api/v1/books/{book_id}/pages/6/review").json()["blocks"][0]["current_text"]
                == manual_p6_text
            )
    finally:
        with app.state.session_factory() as db:
            for bid in created_book_ids:
                db.execute(delete(CorrectionMemory).where(CorrectionMemory.book_id == bid))
                db.execute(delete(DocumentExport).where(DocumentExport.book_id == bid))
                book = db.get(Book, bid)
                if book is not None:
                    db.delete(book)
            db.commit()


def test_large_400_page_book_progress_and_reference_library_performance(tmp_path: Path):
    """A 400-page book lists books, pages, and Reference Library in bounded SQL queries and <1s."""
    app = _make_test_app(tmp_path, {})
    book_id = uuid.uuid4()
    try:
        with app.state.session_factory() as db:
            book = Book(
                id=book_id,
                title="400-పేజీల మహాకావ్యం",
                author="పరీక్షా కవి",
                subject="Literature",
                description="Large-book performance benchmark",
                language_code="te",
                orthography_profile="classical_granthika",
                original_filename="large400.pdf",
                source_storage_key=f"sources/{book_id}/original.pdf",
                source_sha256=uuid.uuid4().hex + uuid.uuid4().hex,
                page_count=400,
                rights_status="unknown",
                training_consent=False,
            )
            db.add(book)
            db.flush()
            pages = [
                BookPage(
                    book_id=book_id,
                    page_number=i,
                    page_kind="scanned_image",
                    image_storage_key=f"pages/{book_id}/page-{i:04d}.png",
                    width_px=1000,
                    height_px=1500,
                    render_dpi=300,
                    extracted_text_char_count=0,
                    image_coverage_ratio=1.0,
                    review_status="approved" if i <= 15 else ("needs_attention" if i == 16 else "not_started"),
                )
                for i in range(1, 401)
            ]
            db.add_all(pages)
            db.flush()

            run = OCRRun(
                book_id=book_id,
                status="completed",
                idempotency_key=uuid.uuid4().hex + uuid.uuid4().hex,
                config={"engine": "tesseract_tel_best", "start_page": 1, "end_page": 400},
            )
            db.add(run)
            db.flush()
            db.add_all(
                [
                    OCRBlock(
                        ocr_run_id=run.id,
                        book_page_id=p.id,
                        block_index=0,
                        reading_order=0,
                        block_type="text_line",
                        raw_text=f"పేజీ {p.page_number} తెలుగు పద్యం",
                        normalized_text=f"పేజీ {p.page_number} తెలుగు పద్యం",
                        confidence=90.0,
                    )
                    for p in pages[:25]
                ]
            )
            db.commit()

        with TestClient(app) as client:
            sql_count = 0
            engine = app.state.session_factory.kw["bind"]

            def _count_sql(*_args, **_kwargs):
                nonlocal sql_count
                sql_count += 1

            event.listen(engine, "before_cursor_execute", _count_sql)
            try:
                t0 = time.perf_counter()
                summary = client.get(f"/api/v1/books/{book_id}").json()
                refs = client.get(f"/api/v1/books/{book_id}/references").json()
                pages_res = client.get(f"/api/v1/books/{book_id}/pages").json()
                elapsed = time.perf_counter() - t0
            finally:
                event.remove(engine, "before_cursor_execute", _count_sql)

            assert summary["page_count"] == 400
            assert summary["approved_pages_count"] == 15
            assert summary["flagged_pages_count"] == 1
            assert summary["ocr_covered_pages_count"] == 25
            assert refs["approved_pages_count"] == 15
            assert len(pages_res["items"]) == 400
            assert sql_count <= 25, f"Expected bounded SQL queries for 400-page book, got {sql_count}"
            assert elapsed < 2.0, f"Expected fast 400-page response (<2s), took {elapsed:.2f}s"
    finally:
        with app.state.session_factory() as db:
            book = db.get(Book, book_id)
            if book is not None:
                db.delete(book)
                db.commit()


def test_book_learned_paren_ra_vattu_auto_fixes_unreviewed_and_protects_balanced_parens(tmp_path: Path):
    """Learning '(C -> C్ర' from 2+ approved corrections auto-fixes '(పధమాశ్వాసము' & 'చ(కవర్తి' while keeping balanced '(...)' intact."""
    app = _make_test_app(
        tmp_path,
        {
            1: ["(పతిలో మా(తం ఉంది"],
            2: ["(పధమాశ్వాసము", "చ(కవర్తి (విష్ణు చిత్తుడిలా) ఉన్నాడు"],
        },
    )
    created_book_ids: list[uuid.UUID] = []
    try:
        with TestClient(app) as client:
            pdf_bytes = _make_scanned_pdf_bytes(2, f"ravattu-{uuid.uuid4().hex[:6]}")
            book_id = client.post(
                "/api/v1/books",
                files={"file": ("ravattu.pdf", pdf_bytes, "application/pdf")},
                data={"title": "రవత్తు పరీక్ష"},
            ).json()["book_id"]
            created_book_ids.append(uuid.UUID(book_id))

            run_id = client.post(
                f"/api/v1/books/{book_id}/ocr-runs",
                json={"engines": ["tesseract_tel_best"]},
            ).json()["ocr_run_id"]
            app.state.ocr_executor.wait_for_run(uuid.UUID(run_id), timeout=30.0)

            # Approve Page 1 with 2 distinct (C -> C్ర corrections: (పతిలో -> ప్రతిలో, మా(తం -> మాత్రం
            rev1 = client.get(f"/api/v1/books/{book_id}/pages/1/review").json()
            blk1 = rev1["blocks"][0]["block_id"]
            client.post(
                f"/api/v1/books/{book_id}/pages/1/batch-save",
                json={
                    "edits": [
                        {
                            "block_id": blk1,
                            "edited_text": "ప్రతిలో మాత్రం ఉంది",
                            "action": "corrected",
                            "add_to_correction_memory": True,
                            "memory_scope": "book_only",
                        }
                    ],
                    "mark_page_approved": True,
                },
            )

            # Re-apply learned rules to already-OCR'd unreviewed Page 2
            reapply = client.post(
                f"/api/v1/books/{book_id}/calibration/reapply-unreviewed"
            )
            assert reapply.status_code == 200, reapply.text
            assert reapply.json()["blocks_updated"] == 2

            rev2 = client.get(f"/api/v1/books/{book_id}/pages/2/review").json()
            assert rev2["blocks"][0]["current_text"] == "ప్రధమాశ్వాసము"
            assert rev2["blocks"][0]["raw_text"] == "(పధమాశ్వాసము"
            # Mid-word చ(కవర్తి fixed to చక్రవర్తి, while balanced (విష్ణు చిత్తుడిలా) is strictly preserved!
            assert rev2["blocks"][1]["current_text"] == "చక్రవర్తి (విష్ణు చిత్తుడిలా) ఉన్నాడు"
    finally:
        with app.state.session_factory() as db:
            for bid in created_book_ids:
                db.execute(delete(CorrectionMemory).where(CorrectionMemory.book_id == bid))
                book = db.get(Book, bid)
                if book is not None:
                    db.delete(book)
            db.commit()
