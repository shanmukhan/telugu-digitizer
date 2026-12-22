"""Safe single-page OCR reprocessing with candidate versioning, book-learning integration, and compare/accept/reject/restore."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from src.api.errors import AppError
from src.common.cache_state import bump_sentence_context_epoch
from src.common.io import sha256_bytes
from src.common.logging_utils import log_event
from src.core.config import AppSettings
from src.db.models import (
    Book,
    BookPage,
    CorrectionMemory,
    DocumentTextBlock,
    DocumentTextVersion,
    ModelRegistry,
    OCRBlock,
    OCRRun,
    ProcessingJob,
    ReviewEdit,
)
from src.evaluation.metrics import normalize_nfc
from src.services.calibration_service import (
    build_book_language_profile,
    extract_recurring_char_patterns,
    harvest_approved_book_corrections,
)
from src.services.ocr_service import (
    ALLOWED_PREPROCESSING_PROFILES,
    OCRJobExecutor,
    canonicalize_engine_name,
    get_or_create_model_registry,
)

LOGGER = logging.getLogger("telugu_digitizer.services.reprocess")

ALLOWED_DECISIONS = {"accept", "reject", "restore_previous"}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _get_or_create_human_draft_version(db: Session, book_id: uuid.UUID) -> DocumentTextVersion:
    existing = db.scalars(
        select(DocumentTextVersion)
        .where(
            DocumentTextVersion.book_id == book_id,
            DocumentTextVersion.origin == "human_approved",
        )
        .order_by(DocumentTextVersion.version_number.desc())
    ).first()
    if existing is not None:
        return existing

    max_ver = db.scalar(
        select(func.coalesce(func.max(DocumentTextVersion.version_number), 0)).where(
            DocumentTextVersion.book_id == book_id
        )
    )
    version = DocumentTextVersion(
        book_id=book_id,
        version_number=int(max_ver or 0) + 1,
        origin="human_approved",
        status="draft",
    )
    db.add(version)
    db.flush()
    return version


def start_page_reprocess(
    *,
    db: Session,
    executor: OCRJobExecutor,
    settings: AppSettings,
    book_id: uuid.UUID,
    page_number: int,
    engine: str | None = None,
    render_dpi: int = 300,
    preprocessing_profile: str = "none",
    tesseract_psm: int = 6,
    apply_book_rules: bool = True,
    use_book_vocab_context: bool = True,
    apply_char_patterns: bool = True,
) -> dict[str, Any]:
    """Launch a candidate-isolated single-page OCR rerun using the book's approved learning context.

    Never overwrites or hides existing OCR output or manual corrections while pending review.
    """
    from src.services.review_service import _resolve_primary_run_id_for_page

    if page_number < 1:
        raise AppError("INVALID_PAGE_NUMBER", "page_number must be >= 1.", status_code=400)
    if preprocessing_profile not in ALLOWED_PREPROCESSING_PROFILES:
        raise AppError(
            "UNSUPPORTED_PREPROCESSING",
            f"Unsupported preprocessing_profile={preprocessing_profile!r}.",
            status_code=400,
        )

    book = db.get(Book, book_id)
    if book is None:
        raise AppError("BOOK_NOT_FOUND", f"Book {book_id} not found.", status_code=404)

    page = db.scalars(
        select(BookPage).where(BookPage.book_id == book.id, BookPage.page_number == page_number)
    ).first()
    if page is None:
        raise AppError(
            "PAGE_NOT_FOUND",
            f"Page {page_number} not found for book {book.id}.",
            status_code=404,
        )

    # Resolve current primary run before creating candidate so we always know the baseline to compare/restore.
    prev_run_id = _resolve_primary_run_id_for_page(db, book.id, page.id)
    prev_run = db.get(OCRRun, prev_run_id) if prev_run_id is not None else None
    prev_model = (
        db.get(ModelRegistry, prev_run.model_registry_id)
        if prev_run is not None and prev_run.model_registry_id is not None
        else None
    )

    if engine and engine.strip():
        canon_engine = canonicalize_engine_name(engine)
    elif prev_model is not None and prev_model.engine_name:
        canon_engine = canonicalize_engine_name(prev_model.engine_name)
    elif settings.enable_paddle_ocr:
        canon_engine = "paddle_ppocrv5_te"
    else:
        canon_engine = "tesseract_tel_best"

    # Harvest any freshly approved pages first so book-specific rules & profile are completely up to date.
    if apply_book_rules or use_book_vocab_context or apply_char_patterns:
        harvest_approved_book_corrections(db, book)
        db.flush()

    approved_pages_cnt = int(
        db.scalar(
            select(func.count(BookPage.id)).where(
                BookPage.book_id == book.id,
                BookPage.review_status == "approved",
            )
        )
        or 0
    )
    active_book_rules = list(
        db.scalars(
            select(CorrectionMemory).where(
                CorrectionMemory.language_code == book.language_code,
                CorrectionMemory.book_id == book.id,
                CorrectionMemory.scope == "book_only",
                CorrectionMemory.status == "active",
                CorrectionMemory.approved_count > CorrectionMemory.rejected_count,
                CorrectionMemory.rejected_count == 0,
            )
        ).all()
    )
    char_patterns_cnt = (
        len(extract_recurring_char_patterns([(r.incorrect_text, r.corrected_text) for r in active_book_rules]))
        if active_book_rules
        else 0
    )
    book_vocab_size = (
        len(build_book_language_profile(db, book).book_vocab)
        if (approved_pages_cnt > 0 or active_book_rules)
        else 0
    )

    provider = executor.get_provider(canon_engine, tesseract_psm=tesseract_psm)
    model_reg = get_or_create_model_registry(db, provider)

    job = ProcessingJob(
        book_id=book.id,
        job_type=f"reprocess:{canon_engine}",
        status="queued",
        progress_current=0,
        progress_total=1,
        error_details={},
    )
    db.add(job)
    db.flush()

    unique_key = sha256_bytes(f"reprocess:{book.id}:{page.page_number}:{uuid.uuid4()}".encode("utf-8"))
    enable_post_learning = bool(apply_book_rules or apply_char_patterns)
    candidate_run = OCRRun(
        book_id=book.id,
        model_registry_id=model_reg.id,
        processing_job_id=job.id,
        status="queued",
        idempotency_key=unique_key,
        config={
            "engine": canon_engine,
            "start_page": page_number,
            "end_page": page_number,
            "render_dpi": int(render_dpi),
            "preprocessing_profile": preprocessing_profile,
            "tesseract_psm": int(tesseract_psm) if canon_engine == "tesseract_tel_best" else None,
            "include_digital_text_pages": True,
            "run_phase": "page_reprocess",
            "candidate_status": "pending_review",
            "previous_primary_run_id": str(prev_run_id) if prev_run_id else None,
            "apply_calibration_corrections": enable_post_learning,
            "apply_calibration_explicit": True,
            "apply_book_rules": bool(apply_book_rules),
            "use_book_vocab_context": bool(use_book_vocab_context),
            "apply_char_patterns": bool(apply_char_patterns),
        },
    )
    db.add(candidate_run)
    db.commit()
    db.refresh(candidate_run)

    executor.submit_runs([candidate_run.id], run_engines={candidate_run.id: canon_engine})
    log_event(
        LOGGER,
        logging.INFO,
        "Queued single-page candidate OCR reprocess",
        book_id=str(book.id),
        page_number=page_number,
        candidate_run_id=str(candidate_run.id),
        engine=canon_engine,
        apply_book_rules=apply_book_rules,
        use_book_vocab_context=use_book_vocab_context,
        apply_char_patterns=apply_char_patterns,
    )
    return {
        "candidate_run_id": candidate_run.id,
        "job_id": job.id,
        "book_id": book.id,
        "page_number": page_number,
        "engine": model_reg.engine_name,
        "model_id": model_reg.model_id,
        "status": candidate_run.status,
        "candidate_status": "pending_review",
        "previous_primary_run_id": prev_run_id,
        "learning_context": {
            "approved_reference_pages_count": approved_pages_cnt,
            "active_book_rules_count": len(active_book_rules),
            "book_vocab_size": book_vocab_size,
            "recurring_char_patterns_count": char_patterns_cnt,
            "apply_book_rules": bool(apply_book_rules),
            "use_book_vocab_context": bool(use_book_vocab_context),
            "apply_char_patterns": bool(apply_char_patterns),
        },
    }


def _load_run_page_snapshot(
    db: Session,
    run_id: uuid.UUID | None,
    page_id: uuid.UUID,
) -> tuple[list[dict[str, Any]], bool]:
    """Load blocks with their raw_text, latest edited/learned text, and applied_rules for one (run, page)."""
    if run_id is None:
        return [], False
    blocks = list(
        db.scalars(
            select(OCRBlock)
            .where(OCRBlock.ocr_run_id == run_id, OCRBlock.book_page_id == page_id)
            .order_by(OCRBlock.reading_order, OCRBlock.block_index)
        ).all()
    )
    if not blocks:
        return [], False

    block_ids = [b.id for b in blocks]
    latest_edit_by_block: dict[uuid.UUID, ReviewEdit] = {}
    has_manual_edits = False
    for ed in db.scalars(
        select(ReviewEdit)
        .where(ReviewEdit.ocr_block_id.in_(block_ids))
        .order_by(ReviewEdit.created_at.asc(), ReviewEdit.id.asc())
    ).all():
        latest_edit_by_block[ed.ocr_block_id] = ed
        if ed.action in ("corrected", "approved", "ignored"):
            has_manual_edits = True

    items: list[dict[str, Any]] = []
    for blk in blocks:
        latest = latest_edit_by_block.get(blk.id)
        cur_txt = latest.edited_text if latest is not None else blk.raw_text
        applied = (
            list(latest.applied_rules)
            if (latest is not None and latest.action == "auto_applied" and isinstance(latest.applied_rules, list))
            else []
        )
        items.append(
            {
                "block_id": blk.id,
                "block_index": blk.block_index,
                "raw_text": blk.raw_text,
                "current_text": cur_txt,
                "confidence": blk.confidence,
                "latest_action": latest.action if latest is not None else None,
                "applied_rules": applied,
            }
        )
    return items, has_manual_edits


def compare_page_reprocess_candidate(
    *,
    db: Session,
    book_id: uuid.UUID,
    page_number: int,
    candidate_run_id: uuid.UUID,
) -> dict[str, Any]:
    """Compare a single-page candidate OCR rerun against the page's previous OCR and manual text."""
    from src.services.review_service import _resolve_primary_run_id_for_page

    book = db.get(Book, book_id)
    if book is None:
        raise AppError("BOOK_NOT_FOUND", f"Book {book_id} not found.", status_code=404)
    page = db.scalars(
        select(BookPage).where(BookPage.book_id == book.id, BookPage.page_number == page_number)
    ).first()
    if page is None:
        raise AppError("PAGE_NOT_FOUND", f"Page {page_number} not found.", status_code=404)

    cand_run = db.get(OCRRun, candidate_run_id)
    if cand_run is None or cand_run.book_id != book.id:
        raise AppError("OCR_RUN_NOT_FOUND", f"Candidate OCR run {candidate_run_id} not found.", status_code=404)

    cfg = cand_run.config or {}
    if cfg.get("run_phase") != "page_reprocess" or int(cfg.get("start_page") or 0) != page_number:
        raise AppError(
            "INVALID_CANDIDATE_RUN",
            f"OCR run {candidate_run_id} is not a single-page reprocess candidate for page {page_number}.",
            status_code=400,
        )

    cand_model = db.get(ModelRegistry, cand_run.model_registry_id) if cand_run.model_registry_id else None
    prev_run_raw = cfg.get("previous_primary_run_id")
    prev_run_id: uuid.UUID | None = None
    if prev_run_raw:
        try:
            prev_run_id = uuid.UUID(str(prev_run_raw))
        except (ValueError, TypeError):
            prev_run_id = None
    if prev_run_id is None:
        resolved = _resolve_primary_run_id_for_page(db, book.id, page.id)
        if resolved is not None and resolved != cand_run.id:
            prev_run_id = resolved

    prev_run = db.get(OCRRun, prev_run_id) if prev_run_id is not None else None
    prev_model = (
        db.get(ModelRegistry, prev_run.model_registry_id)
        if prev_run is not None and prev_run.model_registry_id is not None
        else None
    )

    prev_blocks, has_manual_edits = _load_run_page_snapshot(db, prev_run_id, page.id)
    cand_blocks, _ = _load_run_page_snapshot(db, cand_run.id, page.id)

    prev_raw_text = "\n".join(b["raw_text"] for b in prev_blocks)
    prev_current_text = "\n".join(b["current_text"] for b in prev_blocks)
    cand_raw_text = "\n".join(b["raw_text"] for b in cand_blocks)
    cand_learned_text = "\n".join(b["current_text"] for b in cand_blocks)

    applied_rules_all: list[dict[str, Any]] = []
    for blk in cand_blocks:
        applied_rules_all.extend(blk["applied_rules"])

    max_len = max(len(prev_blocks), len(cand_blocks))
    changed_lines = 0
    line_diffs: list[dict[str, Any]] = []
    for idx in range(max_len):
        pb = prev_blocks[idx] if idx < len(prev_blocks) else None
        cb = cand_blocks[idx] if idx < len(cand_blocks) else None
        p_cur = pb["current_text"] if pb else ""
        c_cur = cb["current_text"] if cb else ""
        changed = normalize_nfc(p_cur).strip() != normalize_nfc(c_cur).strip()
        if changed:
            changed_lines += 1
        line_diffs.append(
            {
                "line_number": idx + 1,
                "previous_raw_text": pb["raw_text"] if pb else None,
                "previous_current_text": p_cur if pb else None,
                "candidate_raw_text": cb["raw_text"] if cb else None,
                "candidate_text": c_cur if cb else None,
                "changed": changed,
                "applied_rules": cb["applied_rules"] if cb else [],
            }
        )

    return {
        "book_id": book.id,
        "page_number": page_number,
        "page_review_status": page.review_status,
        "is_page_approved": page.review_status == "approved",
        "has_manual_edits": has_manual_edits,
        "candidate_run_id": cand_run.id,
        "candidate_status": str(cfg.get("candidate_status") or "pending_review"),
        "run_status": cand_run.status,
        "error_summary": cand_run.error_summary,
        "candidate_engine": cand_model.engine_name if cand_model else cfg.get("engine"),
        "candidate_model_id": cand_model.model_id if cand_model else None,
        "previous_primary_run_id": prev_run_id,
        "previous_engine": prev_model.engine_name if prev_model else None,
        "previous_raw_text": prev_raw_text,
        "previous_current_text": prev_current_text,
        "candidate_raw_text": cand_raw_text,
        "candidate_learned_text": cand_learned_text,
        "applied_rules_count": len(applied_rules_all),
        "applied_rules": applied_rules_all,
        "previous_line_count": len(prev_blocks),
        "candidate_line_count": len(cand_blocks),
        "changed_lines_count": changed_lines,
        "text_changed_vs_current": normalize_nfc(prev_current_text).strip() != normalize_nfc(cand_learned_text).strip(),
        "text_changed_vs_previous_raw": normalize_nfc(prev_raw_text).strip() != normalize_nfc(cand_learned_text).strip(),
        "line_diffs": line_diffs,
        "config": cfg,
    }


def decide_page_reprocess_candidate(
    *,
    db: Session,
    book_id: uuid.UUID,
    page_number: int,
    candidate_run_id: uuid.UUID,
    decision: str,
    keep_page_approved: bool = False,
) -> dict[str, Any]:
    """Accept, reject, or restore previous version for a single-page OCR reprocess candidate.

    Never deletes historical OCR runs, raw OCR blocks, or prior human ReviewEdit rows.
    """
    if decision not in ALLOWED_DECISIONS:
        raise AppError(
            "INVALID_DECISION",
            f"Unsupported decision {decision!r}. Allowed: {sorted(ALLOWED_DECISIONS)}.",
            status_code=400,
        )

    book = db.get(Book, book_id)
    if book is None:
        raise AppError("BOOK_NOT_FOUND", f"Book {book_id} not found.", status_code=404)
    page = db.scalars(
        select(BookPage).where(BookPage.book_id == book.id, BookPage.page_number == page_number)
    ).first()
    if page is None:
        raise AppError("PAGE_NOT_FOUND", f"Page {page_number} not found.", status_code=404)

    cand_run = db.get(OCRRun, candidate_run_id)
    if cand_run is None or cand_run.book_id != book.id:
        raise AppError("OCR_RUN_NOT_FOUND", f"Candidate OCR run {candidate_run_id} not found.", status_code=404)

    cfg = dict(cand_run.config or {})
    if cfg.get("run_phase") != "page_reprocess" or int(cfg.get("start_page") or 0) != page_number:
        raise AppError(
            "INVALID_CANDIDATE_RUN",
            f"OCR run {candidate_run_id} is not a reprocess candidate for page {page_number}.",
            status_code=400,
        )

    if decision == "reject":
        cfg["candidate_status"] = "rejected"
        cfg["rejected_at"] = _utcnow().isoformat()
        cand_run.config = cfg
        db.commit()
        bump_sentence_context_epoch()
        return {
            "book_id": book.id,
            "page_number": page_number,
            "candidate_run_id": cand_run.id,
            "decision": decision,
            "candidate_status": "rejected",
            "active_run_id": uuid.UUID(str(cfg["previous_primary_run_id"]))
            if cfg.get("previous_primary_run_id")
            else None,
            "page_review_status": page.review_status,
        }

    if decision == "accept":
        if cand_run.status != "completed":
            raise AppError(
                "CANDIDATE_NOT_READY",
                f"Cannot accept candidate run with status {cand_run.status!r}; wait for OCR to complete.",
                status_code=409,
            )

        cand_blocks, _ = _load_run_page_snapshot(db, cand_run.id, page.id)
        now_iso = _utcnow().isoformat()
        cfg["candidate_status"] = "accepted"
        cfg["accepted_at"] = now_iso
        cfg.setdefault("previous_review_status", page.review_status)
        cand_run.config = cfg

        # Update active human_approved DocumentTextVersion blocks for THIS page only
        # (historical OCRRun, OCRBlocks, and ReviewEdits remain intact for Restore Previous!).
        version = _get_or_create_human_draft_version(db, book.id)
        db.execute(
            delete(DocumentTextBlock).where(
                DocumentTextBlock.version_id == version.id,
                DocumentTextBlock.book_page_id == page.id,
            )
        )
        for blk in cand_blocks:
            db.add(
                DocumentTextBlock(
                    version_id=version.id,
                    book_page_id=page.id,
                    ocr_block_id=blk["block_id"],
                    final_text=blk["current_text"],
                    reading_order=blk["block_index"],
                    block_role="paragraph",
                )
            )
        if not (keep_page_approved and page.review_status == "approved"):
            page.review_status = "in_review"

        db.commit()
        bump_sentence_context_epoch()
        log_event(
            LOGGER,
            logging.INFO,
            "Accepted single-page OCR reprocess candidate",
            book_id=str(book.id),
            page_number=page_number,
            candidate_run_id=str(cand_run.id),
        )
        return {
            "book_id": book.id,
            "page_number": page_number,
            "candidate_run_id": cand_run.id,
            "decision": decision,
            "candidate_status": "accepted",
            "active_run_id": cand_run.id,
            "page_review_status": page.review_status,
        }

    # decision == "restore_previous"
    prev_run_raw = cfg.get("previous_primary_run_id")
    if not prev_run_raw:
        raise AppError(
            "NO_PREVIOUS_VERSION",
            "No previous OCR run was recorded for this page to restore.",
            status_code=409,
        )
    prev_run_id = uuid.UUID(str(prev_run_raw))
    prev_blocks, _ = _load_run_page_snapshot(db, prev_run_id, page.id)

    cfg["candidate_status"] = "superseded"
    cfg["restored_at"] = _utcnow().isoformat()
    cand_run.config = cfg

    version = _get_or_create_human_draft_version(db, book.id)
    db.execute(
        delete(DocumentTextBlock).where(
            DocumentTextBlock.version_id == version.id,
            DocumentTextBlock.book_page_id == page.id,
        )
    )
    for blk in prev_blocks:
        if blk["latest_action"] == "ignored":
            continue
        db.add(
            DocumentTextBlock(
                version_id=version.id,
                book_page_id=page.id,
                ocr_block_id=blk["block_id"],
                final_text=blk["current_text"],
                reading_order=blk["block_index"],
                block_role="paragraph",
            )
        )
    prev_status = cfg.get("previous_review_status")
    if prev_status in ("not_started", "in_review", "approved", "needs_attention"):
        page.review_status = str(prev_status)

    db.commit()
    bump_sentence_context_epoch()
    log_event(
        LOGGER,
        logging.INFO,
        "Restored previous OCR version after page reprocess",
        book_id=str(book.id),
        page_number=page_number,
        candidate_run_id=str(cand_run.id),
        restored_run_id=str(prev_run_id),
    )
    return {
        "book_id": book.id,
        "page_number": page_number,
        "candidate_run_id": cand_run.id,
        "decision": decision,
        "candidate_status": "superseded",
        "active_run_id": prev_run_id,
        "page_review_status": page.review_status,
    }
