"""Phase 3 review service: block alignment, flagging, append-only edits, and page review status."""

from __future__ import annotations

import io
import logging
import math
import uuid
from typing import Any

from PIL import Image
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from src.api.errors import AppError
from src.common.cache_state import bump_sentence_context_epoch
from src.common.io import sha256_bytes
from src.common.logging_utils import log_event
from src.core.storage import LocalFilesystemStorage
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
    TrainingSample,
)
from src.evaluation.metrics import normalize_nfc
from src.services.book_service import ensure_page_image_rendered
from src.services.ocr_service import is_hidden_candidate_run
from src.services.correction_service import (
    build_suggestion_index,
    create_correction_memory_entry,
    extract_span_and_context,
    extract_word_level_corrections,
    find_block_suggestions_from_index,
    get_cached_suggestion_index,
    is_safe_auto_memory_rule,
)

LOGGER = logging.getLogger("telugu_digitizer.services.review")

ALLOWED_EDIT_ACTIONS = {"corrected", "approved", "reverted", "ignored", "auto_applied"}
ALLOWED_BLOCK_ROLES = {"paragraph", "heading_1", "heading_2", "verse", "ignore"}
ALLOWED_REVIEW_STATUSES = {"not_started", "in_review", "approved", "needs_attention"}


def _bbox_from_block(block: OCRBlock) -> list[float] | None:
    payload = block.raw_engine_payload or {}
    raw_bbox = payload.get("bbox")
    if isinstance(raw_bbox, list) and len(raw_bbox) == 4:
        return [float(v) for v in raw_bbox]
    poly = block.polygon
    if isinstance(poly, list) and poly:
        xs = [float(pt[0]) for pt in poly if isinstance(pt, list) and len(pt) >= 2]
        ys = [float(pt[1]) for pt in poly if isinstance(pt, list) and len(pt) >= 2]
        if xs and ys:
            return [min(xs), min(ys), max(xs), max(ys)]
    return None


def _vertical_overlap_ratio(box_a: list[float], box_b: list[float]) -> float:
    ya1, ya2 = box_a[1], box_a[3]
    yb1, yb2 = box_b[1], box_b[3]
    inter = max(0.0, min(ya2, yb2) - max(ya1, yb1))
    min_h = max(min(ya2 - ya1, yb2 - yb1), 1.0)
    return inter / min_h


def _is_low_confidence(
    engine_name: str | None,
    confidence: float | None,
    *,
    tesseract_threshold: float = 75.0,
    paddle_threshold: float = 0.85,
) -> bool:
    if confidence is None:
        return False
    if engine_name == "tesseract":
        return confidence < tesseract_threshold
    return confidence < paddle_threshold


def _match_comparator_text(
    primary_block: OCRBlock,
    primary_bbox: list[float] | None,
    comparator_blocks_with_bbox: list[tuple[OCRBlock, list[float] | None]],
) -> str | None:
    """Match comparator OCR blocks strictly by vertical bounding-box overlap (never blind index fallback)."""
    _ = primary_block
    if not comparator_blocks_with_bbox or primary_bbox is None:
        return None

    scored_matches: list[tuple[float, float, OCRBlock]] = []
    for comp, comp_bbox in comparator_blocks_with_bbox:
        if comp_bbox is None:
            continue
        y_ov = _vertical_overlap_ratio(primary_bbox, comp_bbox)
        if y_ov < 0.30:
            continue
        x_inter = max(0.0, min(primary_bbox[2], comp_bbox[2]) - max(primary_bbox[0], comp_bbox[0]))
        x_union = max(max(primary_bbox[2], comp_bbox[2]) - min(primary_bbox[0], comp_bbox[0]), 1.0)
        x_overlap = x_inter / max(1.0, min(primary_bbox[2] - primary_bbox[0], comp_bbox[2] - comp_bbox[0]))
        # Guard against matching a different column horizontally when boxes share the same Y band.
        if x_overlap <= 0.0 and (primary_bbox[2] - primary_bbox[0]) < 0.55 * x_union:
            continue
        scored_matches.append((comp_bbox[0], y_ov + 0.5 * (x_inter / x_union), comp))

    if not scored_matches:
        return None
    if len(scored_matches) == 1:
        return scored_matches[0][2].raw_text

    # If one comparator engine split a horizontal line into multiple spans overlapping this band, join left-to-right;
    # otherwise pick highest scoring block.
    joined_parts = [
        m[2].raw_text.strip()
        for m in sorted(scored_matches, key=lambda item: item[0])
        if m[1] >= 0.40 and m[2].raw_text.strip()
    ]
    if joined_parts:
        return " ".join(joined_parts)
    best = max(scored_matches, key=lambda item: item[1])
    return best[2].raw_text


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


def list_book_ocr_runs(db: Session, book_id: uuid.UUID) -> list[dict[str, Any]]:
    """List OCR runs for a book ordered newest first using a single joined query."""
    book = db.get(Book, book_id)
    if book is None:
        raise AppError("BOOK_NOT_FOUND", f"Book {book_id} not found.", status_code=404)

    rows = db.execute(
        select(OCRRun, ModelRegistry, ProcessingJob)
        .outerjoin(ModelRegistry, OCRRun.model_registry_id == ModelRegistry.id)
        .outerjoin(ProcessingJob, OCRRun.processing_job_id == ProcessingJob.id)
        .where(OCRRun.book_id == book_id)
        .order_by(OCRRun.created_at.desc())
    ).all()
    items: list[dict[str, Any]] = []
    for run, model, job in rows:
        items.append(
            {
                "ocr_run_id": run.id,
                "engine": model.engine_name if model else None,
                "model_id": model.model_id if model else None,
                "status": run.status,
                "progress_current": job.progress_current if job else 0,
                "progress_total": job.progress_total if job else 0,
                "started_at": run.started_at,
                "error_summary": run.error_summary,
                "config": run.config or {},
                "created_at": run.created_at,
                "completed_at": run.completed_at,
            }
        )
    return items


def _page_primary_run_sort_key(
    r: dict[str, Any],
    block_count_by_run: dict[uuid.UUID, int],
) -> tuple[bool, str, bool, bool, bool, bool, int]:
    has_blocks = block_count_by_run.get(r["ocr_run_id"], 0) > 0
    cfg = r.get("config") or {}
    is_accepted_reprocess = (
        has_blocks
        and cfg.get("run_phase") == "page_reprocess"
        and cfg.get("candidate_status") == "accepted"
    )
    accepted_at = str(cfg.get("accepted_at") or "") if is_accepted_reprocess else ""
    return (
        is_accepted_reprocess,
        accepted_at,
        has_blocks,
        (r.get("progress_current") or 0) > 0 or r["status"] == "completed",
        r["engine"] == "paddleocr",
        r["status"] == "completed",
        int(r.get("progress_current") or 0),
    )


def get_page_review_payload(
    *,
    db: Session,
    book_id: uuid.UUID,
    page_number: int,
    primary_run_id: uuid.UUID | None = None,
    comparator_run_id: uuid.UUID | None = None,
    low_conf_threshold_tesseract: float = 75.0,
    low_conf_threshold_paddle: float = 0.85,
) -> dict[str, Any]:
    """Build combined side-by-side review payload for one book page."""
    if page_number < 1:
        raise AppError("INVALID_PAGE_NUMBER", "page_number must be >= 1.", status_code=400)
    book = db.get(Book, book_id)
    if book is None:
        raise AppError("BOOK_NOT_FOUND", f"Book {book_id} not found.", status_code=404)

    page = db.scalars(
        select(BookPage).where(BookPage.book_id == book_id, BookPage.page_number == page_number)
    ).first()
    if page is None:
        raise AppError(
            "PAGE_NOT_FOUND",
            f"Page {page_number} not found for book {book_id}.",
            status_code=404,
        )

    runs_info = list_book_ocr_runs(db, book_id)
    usable_runs = [
        r
        for r in runs_info
        if r["status"] in ("completed", "partial") and not is_hidden_candidate_run(r.get("config"))
    ]
    visible_runs = [
        r
        for r in runs_info
        if not is_hidden_candidate_run(r.get("config"))
        and (
            (r.get("config") or {}).get("run_phase") != "page_reprocess"
            or int((r.get("config") or {}).get("start_page") or 0) == page_number
        )
    ]
    page_reprocess_candidates: list[dict[str, Any]] = []
    for r in runs_info:
        rcfg = r.get("config") or {}
        if (
            rcfg.get("run_phase") == "page_reprocess"
            and int(rcfg.get("start_page") or 0) == page_number
            and rcfg.get("candidate_status") in ("pending_review", "accepted")
        ):
            prev_raw = rcfg.get("previous_primary_run_id")
            prev_uuid = None
            if prev_raw:
                try:
                    prev_uuid = uuid.UUID(str(prev_raw))
                except (ValueError, TypeError):
                    prev_uuid = None
            page_reprocess_candidates.append(
                {
                    "candidate_run_id": r["ocr_run_id"],
                    "engine": r["engine"],
                    "model_id": r["model_id"],
                    "run_status": r["status"],
                    "candidate_status": str(rcfg.get("candidate_status") or "pending_review"),
                    "previous_primary_run_id": prev_uuid,
                    "created_at": r["created_at"],
                    "completed_at": r["completed_at"],
                    "error_summary": r.get("error_summary"),
                }
            )

    block_count_by_run: dict[uuid.UUID, int] = {}
    if usable_runs:
        usable_ids = [r["ocr_run_id"] for r in usable_runs]
        counts = db.execute(
            select(OCRBlock.ocr_run_id, func.count(OCRBlock.id))
            .where(OCRBlock.book_page_id == page.id, OCRBlock.ocr_run_id.in_(usable_ids))
            .group_by(OCRBlock.ocr_run_id)
        ).all()
        block_count_by_run = {row[0]: int(row[1]) for row in counts}

    primary_info: dict[str, Any] | None = None
    if primary_run_id is not None:
        primary_info = next((r for r in runs_info if r["ocr_run_id"] == primary_run_id), None)
        if primary_info is None:
            raise AppError(
                "OCR_RUN_NOT_FOUND",
                f"OCR run {primary_run_id} not found for book {book_id}.",
                status_code=404,
            )
    elif usable_runs:
        # Prefer accepted single-page reprocess runs for THIS page, then runs that extracted
        # blocks on this page (preferring PaddleOCR PP-OCRv5 over Tesseract when both populated).
        primary_info = max(
            usable_runs,
            key=lambda r: _page_primary_run_sort_key(r, block_count_by_run),
        )

    comparator_info: dict[str, Any] | None = None
    if comparator_run_id is not None:
        comparator_info = next((r for r in runs_info if r["ocr_run_id"] == comparator_run_id), None)
    elif primary_info is not None:
        others = [
            r
            for r in usable_runs
            if r["ocr_run_id"] != primary_info["ocr_run_id"]
            and r["engine"] != primary_info["engine"]
            and (block_count_by_run.get(r["ocr_run_id"], 0) > 0 or (r.get("progress_current") or 0) > 0)
        ]
        comparator_info = (
            max(
                others,
                key=lambda r: (
                    block_count_by_run.get(r["ocr_run_id"], 0) > 0,
                    r["status"] == "completed",
                    r.get("progress_current") or 0,
                ),
            )
            if others
            else None
        )

    primary_blocks: list[OCRBlock] = []
    if primary_info is not None:
        primary_blocks = list(
            db.scalars(
                select(OCRBlock)
                .where(
                    OCRBlock.ocr_run_id == primary_info["ocr_run_id"],
                    OCRBlock.book_page_id == page.id,
                )
                .order_by(OCRBlock.reading_order, OCRBlock.block_index)
            ).all()
        )

    comparator_blocks: list[OCRBlock] = []
    if comparator_info is not None:
        comparator_blocks = list(
            db.scalars(
                select(OCRBlock)
                .where(
                    OCRBlock.ocr_run_id == comparator_info["ocr_run_id"],
                    OCRBlock.book_page_id == page.id,
                )
                .order_by(OCRBlock.reading_order, OCRBlock.block_index)
            ).all()
        )

    by_incorrect, books_by_pair = get_cached_suggestion_index(
        db=db,
        book_id=book.id,
        language_code=book.language_code,
        include_global=True,
    )
    comparator_blocks_with_bbox = [(comp, _bbox_from_block(comp)) for comp in comparator_blocks]

    edits_by_block: dict[uuid.UUID, list[ReviewEdit]] = {}
    doc_role_by_block: dict[uuid.UUID, str] = {}
    if primary_blocks:
        primary_block_ids = [b.id for b in primary_blocks]
        all_edits = list(
            db.scalars(
                select(ReviewEdit)
                .where(ReviewEdit.ocr_block_id.in_(primary_block_ids))
                .order_by(ReviewEdit.created_at.asc(), ReviewEdit.id.asc())
            ).all()
        )
        for edit in all_edits:
            edits_by_block.setdefault(edit.ocr_block_id, []).append(edit)

        draft_ver = db.scalars(
            select(DocumentTextVersion)
            .where(
                DocumentTextVersion.book_id == book.id,
                DocumentTextVersion.origin == "human_approved",
            )
            .order_by(DocumentTextVersion.version_number.desc())
        ).first()
        if draft_ver is not None:
            for dblk in db.scalars(
                select(DocumentTextBlock).where(
                    DocumentTextBlock.version_id == draft_ver.id,
                    DocumentTextBlock.ocr_block_id.in_(primary_block_ids),
                )
            ).all():
                if dblk.ocr_block_id is not None:
                    doc_role_by_block[dblk.ocr_block_id] = dblk.block_role

    review_blocks: list[dict[str, Any]] = []
    primary_engine = primary_info["engine"] if primary_info else None
    for idx, blk in enumerate(primary_blocks):
        edits = edits_by_block.get(blk.id, [])
        latest_edit = edits[-1] if edits else None
        current_text = latest_edit.edited_text if latest_edit else blk.raw_text
        latest_action = latest_edit.action if latest_edit else None
        block_role = doc_role_by_block.get(
            blk.id,
            "ignore" if latest_action == "ignored" else "paragraph",
        )
        bbox = _bbox_from_block(blk)
        comp_text = _match_comparator_text(blk, bbox, comparator_blocks_with_bbox)

        disagreement = False
        if comp_text is not None:
            disagreement = normalize_nfc(blk.raw_text).strip() != normalize_nfc(comp_text).strip()

        low_conf = _is_low_confidence(
            primary_engine,
            blk.confidence,
            tesseract_threshold=low_conf_threshold_tesseract,
            paddle_threshold=low_conf_threshold_paddle,
        )
        short_or_empty = len(blk.raw_text.strip()) <= 1
        suggestions = find_block_suggestions_from_index(
            by_incorrect=by_incorrect,
            books_by_pair=books_by_pair,
            block_text=current_text,
            book_id=book.id,
        )

        auto_applied_rules = (
            list(latest_edit.applied_rules)
            if (latest_edit and latest_action == "auto_applied" and isinstance(latest_edit.applied_rules, list))
            else []
        )
        auto_applied_flag = latest_action == "auto_applied" and (
            bool(auto_applied_rules)
            or normalize_nfc(current_text).strip() != normalize_nfc(blk.raw_text).strip()
        )

        review_blocks.append(
            {
                "block_id": blk.id,
                "block_index": blk.block_index,
                "reading_order": blk.reading_order,
                "block_type": blk.block_type,
                "block_role": block_role,
                "raw_text": blk.raw_text,
                "normalized_text": blk.normalized_text,
                "current_text": current_text,
                "is_edited": bool(latest_edit and current_text != blk.raw_text),
                "latest_action": latest_action,
                "auto_applied_flag": auto_applied_flag,
                "auto_applied_rules": auto_applied_rules,
                "confidence": blk.confidence,
                "low_confidence_flag": low_conf,
                "disagreement_flag": disagreement,
                "short_or_empty_flag": short_or_empty,
                "comparator_text": comp_text,
                "polygon": blk.polygon,
                "bbox": bbox,
                "suggestions": suggestions,
                "edit_history": [
                    {
                        "edit_id": e.id,
                        "previous_text": e.previous_text,
                        "edited_text": e.edited_text,
                        "action": e.action,
                        "reviewer_id": e.reviewer_id,
                        "review_note": e.review_note,
                        "applied_rules": e.applied_rules,
                        "created_at": e.created_at,
                    }
                    for e in edits[-10:]
                ],
            }
        )

    return {
        "book_id": book.id,
        "book_title": book.title,
        "page_id": page.id,
        "page_number": page.page_number,
        "page_count": book.page_count,
        "page_kind": page.page_kind,
        "width_px": page.width_px,
        "height_px": page.height_px,
        "render_dpi": page.render_dpi,
        "review_status": page.review_status,
        "digital_text_content": page.digital_text_content,
        "available_runs": visible_runs,
        "primary_run_id": primary_info["ocr_run_id"] if primary_info else None,
        "primary_engine": primary_engine,
        "primary_model_id": primary_info["model_id"] if primary_info else None,
        "comparator_run_id": comparator_info["ocr_run_id"] if comparator_info else None,
        "comparator_engine": comparator_info["engine"] if comparator_info else None,
        "blocks": review_blocks,
        "page_reprocess_candidates": page_reprocess_candidates,
    }


def _evaluate_auto_applied_rule_feedback(
    latest_edit: ReviewEdit | None,
    *,
    action: str,
    edited_text: str,
    reject_auto_applied_rules: bool = False,
) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    """Determine per-rule positive/negative evidence without penalizing surviving rules on multi-word lines."""
    if (
        latest_edit is None
        or latest_edit.action != "auto_applied"
        or not isinstance(latest_edit.applied_rules, list)
    ):
        return [], []

    approved_ids: list[uuid.UUID] = []
    rejected_ids: list[uuid.UUID] = []

    if action == "reverted" and reject_auto_applied_rules:
        for rule_item in latest_edit.applied_rules:
            cid_raw = rule_item.get("correction_id") if isinstance(rule_item, dict) else None
            if cid_raw:
                try:
                    rejected_ids.append(uuid.UUID(str(cid_raw)))
                except (ValueError, TypeError):
                    pass
        return approved_ids, rejected_ids

    edited_nfc = normalize_nfc(edited_text).strip()
    auto_nfc = normalize_nfc(latest_edit.edited_text).strip()

    if action == "approved" and edited_nfc == auto_nfc:
        for rule_item in latest_edit.applied_rules:
            cid_raw = rule_item.get("correction_id") if isinstance(rule_item, dict) else None
            if cid_raw:
                try:
                    approved_ids.append(uuid.UUID(str(cid_raw)))
                except (ValueError, TypeError):
                    pass
        return approved_ids, rejected_ids

    if action == "corrected" and edited_nfc != auto_nfc:
        for rule_item in latest_edit.applied_rules:
            if not isinstance(rule_item, dict):
                continue
            cid_raw = rule_item.get("correction_id")
            if not cid_raw:
                continue
            try:
                cid = uuid.UUID(str(cid_raw))
            except (ValueError, TypeError):
                continue
            orig = normalize_nfc(str(rule_item.get("original") or "")).strip()
            repl = normalize_nfc(str(rule_item.get("replacement") or "")).strip()
            if not repl:
                rejected_ids.append(cid)
                continue
            # If the reviewer kept this rule's replacement (and did not restore its original text),
            # the human edit was elsewhere on the line — never penalize this valid rule.
            repl_kept = edited_nfc.count(repl) >= max(1, auto_nfc.count(repl))
            orig_restored = bool(orig and orig != repl and edited_nfc.count(orig) > auto_nfc.count(orig))
            if repl_kept and not orig_restored:
                approved_ids.append(cid)
            else:
                rejected_ids.append(cid)
    return approved_ids, rejected_ids


def _maybe_record_training_sample(
    *,
    db: Session,
    storage: LocalFilesystemStorage | None,
    book: Book | None,
    page: BookPage,
    block: OCRBlock,
    verified_text: str,
    reviewer_id: str | None,
    preloaded_image: Image.Image | None = None,
    existing_samples_by_key: dict[str, TrainingSample] | None = None,
) -> None:
    """When book.training_consent is True, crop the verified line region and store a TrainingSample."""
    if storage is None or book is None or not book.training_consent:
        return
    if not verified_text.strip():
        return
    bbox = _bbox_from_block(block)
    if bbox is None or len(bbox) != 4:
        return
    try:
        if preloaded_image is not None:
            w, h = preloaded_image.size
            x1 = max(0, min(int(bbox[0]), w - 1))
            y1 = max(0, min(int(bbox[1]), h - 1))
            x2 = max(x1 + 1, min(int(bbox[2]), w))
            y2 = max(y1 + 1, min(int(bbox[3]), h))
            crop = preloaded_image.crop((x1, y1, x2, y2))
            buf = io.BytesIO()
            crop.save(buf, format="PNG")
            crop_bytes = buf.getvalue()
        else:
            img_path = ensure_page_image_rendered(db=None, storage=storage, book=book, page=page)
            with Image.open(img_path) as im:
                w, h = im.size
                x1 = max(0, min(int(bbox[0]), w - 1))
                y1 = max(0, min(int(bbox[1]), h - 1))
                x2 = max(x1 + 1, min(int(bbox[2]), w))
                y2 = max(y1 + 1, min(int(bbox[3]), h))
                crop = im.crop((x1, y1, x2, y2))
                buf = io.BytesIO()
                crop.save(buf, format="PNG")
                crop_bytes = buf.getvalue()
        crop_key = f"training_crops/{book.id}/{block.id}.png"
        storage.write_bytes(crop_key, crop_bytes, read_only=False)
        crop_sha = sha256_bytes(crop_bytes)

        if existing_samples_by_key is not None:
            existing = existing_samples_by_key.get(crop_key)
        else:
            existing = db.scalars(
                select(TrainingSample).where(
                    TrainingSample.book_id == book.id,
                    TrainingSample.image_crop_storage_key == crop_key,
                )
            ).first()
        if existing is None:
            sample = TrainingSample(
                book_id=book.id,
                book_page_id=page.id,
                image_crop_storage_key=crop_key,
                image_crop_sha256=crop_sha,
                ocr_text=block.raw_text,
                verified_text=verified_text,
                annotation_status="verified",
                reviewer_id=reviewer_id,
                allowed_for_training=True,
            )
            db.add(sample)
            if existing_samples_by_key is not None:
                existing_samples_by_key[crop_key] = sample
        else:
            existing.image_crop_sha256 = crop_sha
            existing.verified_text = verified_text
            existing.annotation_status = "verified"
            existing.reviewer_id = reviewer_id
            existing.allowed_for_training = True
    except Exception as exc:
        # Never block review edit saving if optional crop extraction fails, but always log it.
        log_event(
            LOGGER,
            logging.WARNING,
            "Skipped optional training crop capture due to error",
            book_id=str(book.id),
            block_id=str(block.id),
            error_type=type(exc).__name__,
            error_message=str(exc),
        )


def submit_block_edit(
    *,
    db: Session,
    block_id: uuid.UUID,
    edited_text: str,
    action: str = "corrected",
    block_role: str | None = None,
    review_note: str | None = None,
    reviewer_id: str | None = None,
    add_to_correction_memory: bool = False,
    memory_scope: str = "book_only",
    correction_type: str | None = None,
    incorrect_span: str | None = None,
    corrected_span: str | None = None,
    auto_filter_noise: bool = False,
    reject_auto_applied_rules: bool = False,
    storage: LocalFilesystemStorage | None = None,
) -> dict[str, Any]:
    """Persist an append-only review edit without ever overwriting ocr_blocks.raw_text."""
    if action not in ALLOWED_EDIT_ACTIONS:
        raise AppError(
            "INVALID_REVIEW_ACTION",
            f"Unsupported action {action!r}. Allowed: {sorted(ALLOWED_EDIT_ACTIONS)}.",
            status_code=400,
        )
    if block_role is not None and block_role not in ALLOWED_BLOCK_ROLES:
        raise AppError(
            "INVALID_BLOCK_ROLE",
            f"Unsupported block_role {block_role!r}. Allowed: {sorted(ALLOWED_BLOCK_ROLES)}.",
            status_code=400,
        )

    blk = db.get(OCRBlock, block_id)
    if blk is None:
        raise AppError("OCR_BLOCK_NOT_FOUND", f"OCR block {block_id} not found.", status_code=404)

    page = db.get(BookPage, blk.book_page_id)
    if page is None:
        raise AppError("PAGE_NOT_FOUND", "Associated book page not found.", status_code=404)
    book = db.get(Book, page.book_id)

    latest_edit = db.scalars(
        select(ReviewEdit)
        .where(ReviewEdit.ocr_block_id == blk.id)
        .order_by(ReviewEdit.created_at.desc(), ReviewEdit.id.desc())
    ).first()
    previous_text = latest_edit.edited_text if latest_edit else blk.raw_text

    edit_row = ReviewEdit(
        ocr_block_id=blk.id,
        previous_text=previous_text,
        edited_text=edited_text,
        action=action,
        reviewer_id=reviewer_id,
        review_note=review_note,
    )
    db.add(edit_row)

    # Update or insert the human-approved draft version block for persistence across restarts.
    version = _get_or_create_human_draft_version(db, page.book_id)
    doc_block = db.scalars(
        select(DocumentTextBlock).where(
            DocumentTextBlock.version_id == version.id,
            DocumentTextBlock.ocr_block_id == blk.id,
        )
    ).first()
    effective_role = (
        "ignore"
        if action == "ignored"
        else (block_role if block_role is not None else (doc_block.block_role if doc_block else "paragraph"))
    )
    if action == "reverted" and block_role is None:
        effective_role = "paragraph"

    if doc_block is None:
        db.add(
            DocumentTextBlock(
                version_id=version.id,
                book_page_id=page.id,
                ocr_block_id=blk.id,
                final_text=edited_text,
                reading_order=blk.reading_order if blk.reading_order is not None else blk.block_index,
                block_role=effective_role,
            )
        )
    else:
        doc_block.final_text = edited_text
        doc_block.block_role = effective_role

    if page.review_status == "not_started":
        page.review_status = "in_review"

    if action in ("corrected", "approved") and effective_role != "ignore":
        _maybe_record_training_sample(
            db=db,
            storage=storage,
            book=book,
            page=page,
            block=blk,
            verified_text=edited_text,
            reviewer_id=reviewer_id,
        )

    # Track positive/negative evidence per rule when approving, overriding, or reverting an auto-applied correction.
    approved_rule_ids, rejected_rule_ids = _evaluate_auto_applied_rule_feedback(
        latest_edit,
        action=action,
        edited_text=edited_text,
        reject_auto_applied_rules=reject_auto_applied_rules,
    )
    feedback_ids = list({*approved_rule_ids, *rejected_rule_ids})
    if feedback_ids:
        cm_by_id = {
            cm.id: cm
            for cm in db.scalars(select(CorrectionMemory).where(CorrectionMemory.id.in_(feedback_ids))).all()
        }
        for cid in approved_rule_ids:
            if cid in cm_by_id:
                cm_by_id[cid].approved_count += 1
        for cid in rejected_rule_ids:
            if cid in cm_by_id:
                cm_by_id[cid].rejected_count += 1

    correction_entry_id: uuid.UUID | None = None
    recorded_book_only_for_blk = False
    diff_base_text = blk.raw_text
    if add_to_correction_memory and action == "corrected" and diff_base_text.strip() != edited_text.strip():
        if incorrect_span and corrected_span:
            _, _, left_ctx, right_ctx = extract_span_and_context(diff_base_text, edited_text)
            mem = create_correction_memory_entry(
                db=db,
                incorrect_text=incorrect_span,
                corrected_text=corrected_span,
                left_context=left_ctx,
                right_context=right_ctx,
                correction_type=correction_type,
                scope=memory_scope,
                book_id=page.book_id,
                source_ocr_block_id=blk.id,
                source_page_number=page.page_number,
            )
            correction_entry_id = mem.id
            if memory_scope == "book_only":
                recorded_book_only_for_blk = True
        else:
            # Always learn from immutable raw OCR -> human text at the word level (never chained typos).
            for inc, cor, left_ctx, right_ctx in extract_word_level_corrections(diff_base_text, edited_text):
                if auto_filter_noise:
                    is_safe, _ = is_safe_auto_memory_rule(inc, cor)
                    if not is_safe:
                        continue
                mem = create_correction_memory_entry(
                    db=db,
                    incorrect_text=inc,
                    corrected_text=cor,
                    left_context=left_ctx,
                    right_context=right_ctx,
                    correction_type=correction_type,
                    scope=memory_scope,
                    book_id=page.book_id,
                    source_ocr_block_id=blk.id,
                    source_page_number=page.page_number,
                )
                if correction_entry_id is None:
                    correction_entry_id = mem.id
                if memory_scope == "book_only":
                    recorded_book_only_for_blk = True

    if page.review_status == "approved" and book is not None:
        from src.services.calibration_service import harvest_approved_book_corrections

        db.flush()
        harvest_approved_book_corrections(
            db,
            book,
            page_ids=[page.id],
            skip_block_ids={blk.id} if recorded_book_only_for_blk else None,
        )

    db.commit()
    bump_sentence_context_epoch()
    db.refresh(edit_row)
    db.refresh(page)

    log_event(
        LOGGER,
        logging.INFO,
        "Saved append-only block review edit",
        block_id=str(blk.id),
        page_number=page.page_number,
        action=action,
        block_role=effective_role,
        correction_memory_id=str(correction_entry_id) if correction_entry_id else None,
    )
    return {
        "edit_id": edit_row.id,
        "block_id": blk.id,
        "raw_text": blk.raw_text,
        "previous_text": edit_row.previous_text,
        "current_text": edit_row.edited_text,
        "action": edit_row.action,
        "block_role": effective_role,
        "page_review_status": page.review_status,
        "correction_memory_id": correction_entry_id,
        "created_at": edit_row.created_at,
    }


def insert_manual_review_block(
    *,
    db: Session,
    book_id: uuid.UUID,
    page_number: int,
    text: str,
    block_role: str = "paragraph",
    primary_run_id: uuid.UUID | None = None,
    bbox: list[float] | None = None,
) -> dict[str, Any]:
    """Insert a reviewer-authored line block when OCR missed a printed line."""
    cleaned = text.strip()
    if not cleaned:
        raise AppError("EMPTY_BLOCK_TEXT", "Manual block text must not be empty.", status_code=400)
    if block_role not in ALLOWED_BLOCK_ROLES:
        raise AppError(
            "INVALID_BLOCK_ROLE",
            f"Unsupported block_role {block_role!r}. Allowed: {sorted(ALLOWED_BLOCK_ROLES)}.",
            status_code=400,
        )

    polygon: list[list[float]] | None = None
    if bbox is not None:
        if len(bbox) != 4:
            raise AppError("INVALID_BBOX", "bbox must contain 4 numbers [x1, y1, x2, y2].", status_code=400)
        x1, y1, x2, y2 = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
        if not all(math.isfinite(v) for v in (x1, y1, x2, y2)) or x2 < x1 or y2 < y1:
            raise AppError("INVALID_BBOX", "bbox coordinates must be finite with x2 >= x1 and y2 >= y1.", status_code=400)
        polygon = [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]

    page = db.scalars(
        select(BookPage).where(BookPage.book_id == book_id, BookPage.page_number == page_number)
    ).first()
    if page is None:
        raise AppError("PAGE_NOT_FOUND", f"Page {page_number} not found for book {book_id}.", status_code=404)

    target_run: OCRRun | None = None
    if primary_run_id is not None:
        target_run = db.get(OCRRun, primary_run_id)
    if target_run is None:
        runs_info = list_book_ocr_runs(db, book_id)
        usable = [r for r in runs_info if r["status"] in ("completed", "partial")]
        if usable:
            paddle = [r for r in usable if r["engine"] == "paddleocr"]
            chosen = paddle[0] if paddle else usable[0]
            target_run = db.get(OCRRun, chosen["ocr_run_id"])
    if target_run is None:
        raise AppError(
            "NO_OCR_RUN_AVAILABLE",
            "Run OCR on this book first before inserting manual OCR blocks.",
            status_code=409,
        )

    max_idx = db.scalar(
        select(func.coalesce(func.max(OCRBlock.block_index), -1)).where(
            OCRBlock.ocr_run_id == target_run.id,
            OCRBlock.book_page_id == page.id,
        )
    )
    next_idx = int(max_idx if max_idx is not None else -1) + 1

    new_blk = OCRBlock(
        ocr_run_id=target_run.id,
        book_page_id=page.id,
        block_index=next_idx,
        block_type="manual_line",
        raw_text=cleaned,
        normalized_text=normalize_nfc(cleaned),
        confidence=None,
        polygon=polygon,
        reading_order=next_idx,
        raw_engine_payload={"source": "human_inserted", **({"bbox": bbox} if bbox is not None else {})},
    )
    db.add(new_blk)
    db.flush()

    version = _get_or_create_human_draft_version(db, page.book_id)
    db.add(
        DocumentTextBlock(
            version_id=version.id,
            book_page_id=page.id,
            ocr_block_id=new_blk.id,
            final_text=cleaned,
            reading_order=next_idx,
            block_role=block_role,
        )
    )
    if page.review_status == "not_started":
        page.review_status = "in_review"
    db.commit()
    db.refresh(new_blk)
    return {
        "block_id": new_blk.id,
        "ocr_run_id": target_run.id,
        "block_index": new_blk.block_index,
        "reading_order": new_blk.reading_order,
        "block_type": new_blk.block_type,
        "block_role": block_role,
        "raw_text": new_blk.raw_text,
        "current_text": new_blk.raw_text,
    }


def update_digital_page_text(
    *,
    db: Session,
    book_id: uuid.UUID,
    page_number: int,
    digital_text_content: str,
) -> dict[str, Any]:
    """Update extracted digital text on a born-digital or mixed page during human review."""
    page = db.scalars(
        select(BookPage).where(BookPage.book_id == book_id, BookPage.page_number == page_number)
    ).first()
    if page is None:
        raise AppError("PAGE_NOT_FOUND", f"Page {page_number} not found for book {book_id}.", status_code=404)
    page.digital_text_content = digital_text_content
    page.extracted_text_char_count = sum(1 for ch in digital_text_content if not ch.isspace())
    if page.review_status == "not_started":
        page.review_status = "in_review"
    db.commit()
    db.refresh(page)
    return {
        "book_id": book_id,
        "page_number": page.page_number,
        "page_kind": page.page_kind,
        "extracted_text_char_count": page.extracted_text_char_count,
        "text": page.digital_text_content or "",
        "review_status": page.review_status,
    }


def update_page_review_status(
    *,
    db: Session,
    book_id: uuid.UUID,
    page_number: int,
    review_status: str,
    primary_run_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Update a page's review status and ensure human text blocks are snapshotted when approved."""
    if review_status not in ALLOWED_REVIEW_STATUSES:
        raise AppError(
            "INVALID_REVIEW_STATUS",
            f"Unsupported review_status {review_status!r}. Allowed: {sorted(ALLOWED_REVIEW_STATUSES)}.",
            status_code=400,
        )

    page = db.scalars(
        select(BookPage).where(BookPage.book_id == book_id, BookPage.page_number == page_number)
    ).first()
    if page is None:
        raise AppError(
            "PAGE_NOT_FOUND",
            f"Page {page_number} not found for book {book_id}.",
            status_code=404,
        )

    page.review_status = review_status
    db.flush()

    if review_status == "approved":
        version = _get_or_create_human_draft_version(db, book_id)
        resolved_run_id = primary_run_id or _resolve_primary_run_id_for_page(db, book_id, page.id)
        if resolved_run_id is not None:
            run_blocks = list(
                db.scalars(
                    select(OCRBlock)
                    .where(
                        OCRBlock.ocr_run_id == resolved_run_id,
                        OCRBlock.book_page_id == page.id,
                    )
                    .order_by(OCRBlock.reading_order, OCRBlock.block_index)
                ).all()
            )
            if run_blocks:
                run_block_ids = [b.id for b in run_blocks]
                existing_doc_block_ids = set(
                    db.scalars(
                        select(DocumentTextBlock.ocr_block_id).where(
                            DocumentTextBlock.version_id == version.id,
                            DocumentTextBlock.ocr_block_id.in_(run_block_ids),
                        )
                    ).all()
                )
                missing_blocks = [b for b in run_blocks if b.id not in existing_doc_block_ids]
                if missing_blocks:
                    missing_ids = [b.id for b in missing_blocks]
                    latest_edit_by_block: dict[uuid.UUID, ReviewEdit] = {}
                    for edit in db.scalars(
                        select(ReviewEdit)
                        .where(ReviewEdit.ocr_block_id.in_(missing_ids))
                        .order_by(ReviewEdit.created_at.asc(), ReviewEdit.id.asc())
                    ).all():
                        latest_edit_by_block[edit.ocr_block_id] = edit

                    approved_auto_rule_ids: list[uuid.UUID] = []
                    for blk in missing_blocks:
                        latest_ed = latest_edit_by_block.get(blk.id)
                        if latest_ed is not None and latest_ed.action == "ignored":
                            continue
                        final_txt = latest_ed.edited_text if latest_ed is not None else blk.raw_text
                        if latest_ed is not None and latest_ed.action == "auto_applied":
                            db.add(
                                ReviewEdit(
                                    ocr_block_id=blk.id,
                                    previous_text=final_txt,
                                    edited_text=final_txt,
                                    action="approved",
                                    review_note="Page approval confirmed auto-applied correction",
                                )
                            )
                            if isinstance(latest_ed.applied_rules, list):
                                for rule_item in latest_ed.applied_rules:
                                    cid_raw = rule_item.get("correction_id") if isinstance(rule_item, dict) else None
                                    if cid_raw:
                                        try:
                                            approved_auto_rule_ids.append(uuid.UUID(str(cid_raw)))
                                        except (ValueError, TypeError):
                                            pass
                        db.add(
                            DocumentTextBlock(
                                version_id=version.id,
                                book_page_id=page.id,
                                ocr_block_id=blk.id,
                                final_text=final_txt,
                                reading_order=blk.reading_order if blk.reading_order is not None else blk.block_index,
                                block_role="paragraph",
                            )
                        )
                    if approved_auto_rule_ids:
                        for cm in db.scalars(
                            select(CorrectionMemory).where(CorrectionMemory.id.in_(approved_auto_rule_ids))
                        ).all():
                            cm.approved_count += 1

        # Incrementally harvest book-specific rules from this newly approved reference page.
        book_row = db.get(Book, book_id)
        if book_row is not None:
            from src.services.calibration_service import harvest_approved_book_corrections

            db.flush()
            harvest_approved_book_corrections(db, book_row, page_ids=[page.id])

        # If all scanned/mixed pages in the book are approved, mark the version approved.
        remaining_unapproved = db.scalar(
            select(func.count(BookPage.id)).where(
                BookPage.book_id == book_id,
                BookPage.page_kind != "digital_text",
                BookPage.review_status != "approved",
            )
        )
        if int(remaining_unapproved or 0) == 0:
            version.status = "approved"

    db.commit()
    bump_sentence_context_epoch()
    db.refresh(page)
    return {
        "book_id": book_id,
        "page_number": page.page_number,
        "review_status": page.review_status,
    }


def _resolve_primary_run_id_for_page(
    db: Session,
    book_id: uuid.UUID,
    page_id: uuid.UUID,
) -> uuid.UUID | None:
    """Resolve the best usable OCRRun ID for a page without loading full review suggestions."""
    runs_info = list_book_ocr_runs(db, book_id)
    usable_runs = [
        r
        for r in runs_info
        if r["status"] in ("completed", "partial") and not is_hidden_candidate_run(r.get("config"))
    ]
    if not usable_runs:
        return None
    usable_ids = [r["ocr_run_id"] for r in usable_runs]
    counts = db.execute(
        select(OCRBlock.ocr_run_id, func.count(OCRBlock.id))
        .where(OCRBlock.book_page_id == page_id, OCRBlock.ocr_run_id.in_(usable_ids))
        .group_by(OCRBlock.ocr_run_id)
    ).all()
    block_count_by_run = {row[0]: int(row[1]) for row in counts}
    best = max(
        usable_runs,
        key=lambda r: _page_primary_run_sort_key(r, block_count_by_run),
    )
    return best["ocr_run_id"]


def batch_save_and_approve_page(
    *,
    db: Session,
    storage: LocalFilesystemStorage | None,
    book_id: uuid.UUID,
    page_number: int,
    primary_run_id: uuid.UUID | None = None,
    edits: list[dict[str, Any]] | None = None,
    approve_remaining_blocks: bool = True,
    mark_page_approved: bool = True,
) -> dict[str, Any]:
    """Atomically persist all edited drafts, record filtered correction memory, and approve the page."""
    if page_number < 1:
        raise AppError("INVALID_PAGE_NUMBER", "page_number must be >= 1.", status_code=400)
    book = db.get(Book, book_id)
    if book is None:
        raise AppError("BOOK_NOT_FOUND", f"Book {book_id} not found.", status_code=404)

    page = db.scalars(
        select(BookPage).where(BookPage.book_id == book_id, BookPage.page_number == page_number)
    ).first()
    if page is None:
        raise AppError(
            "PAGE_NOT_FOUND",
            f"Page {page_number} not found for book {book_id}.",
            status_code=404,
        )

    version = _get_or_create_human_draft_version(db, book.id)
    edits_list = edits or []
    edited_block_ids: set[uuid.UUID] = set()
    memory_recorded_book_only_ids: set[uuid.UUID] = set()
    batch_approved_rule_ids: list[uuid.UUID] = []
    batch_rejected_rule_ids: list[uuid.UUID] = []
    saved_edits_count = 0
    approved_blocks_count = 0
    memory_created_count = 0
    memory_skipped_noise_count = 0

    # Open the page scan ONCE per batch and preload existing TrainingSample rows when training_consent is on.
    page_crop_image: Image.Image | None = None
    existing_samples_by_key: dict[str, TrainingSample] | None = None
    if storage is not None and book.training_consent:
        existing_samples_by_key = {
            s.image_crop_storage_key: s
            for s in db.scalars(
                select(TrainingSample).where(
                    TrainingSample.book_id == book.id,
                    TrainingSample.book_page_id == page.id,
                )
            ).all()
        }
        try:
            img_path = ensure_page_image_rendered(db=None, storage=storage, book=book, page=page)
            page_crop_image = Image.open(img_path)
            page_crop_image.load()
        except Exception as exc:
            log_event(
                LOGGER,
                logging.WARNING,
                "Skipped batch page image open for training crop capture",
                book_id=str(book.id),
                page_number=page.page_number,
                error_type=type(exc).__name__,
                error_message=str(exc),
            )
            page_crop_image = None

    try:
        # Bulk preload target blocks, latest edits, and existing DocumentTextBlocks to eliminate N+1 SQL loops.
        target_edit_block_ids = list({item["block_id"] for item in edits_list})
        preloaded_blocks: dict[uuid.UUID, OCRBlock] = {}
        preloaded_latest_edits: dict[uuid.UUID, ReviewEdit] = {}
        preloaded_doc_blocks: dict[uuid.UUID, DocumentTextBlock] = {}
        if target_edit_block_ids:
            for b_row in db.scalars(
                select(OCRBlock).where(
                    OCRBlock.id.in_(target_edit_block_ids),
                    OCRBlock.book_page_id == page.id,
                )
            ).all():
                preloaded_blocks[b_row.id] = b_row

            for e_row in db.scalars(
                select(ReviewEdit)
                .where(ReviewEdit.ocr_block_id.in_(target_edit_block_ids))
                .distinct(ReviewEdit.ocr_block_id)
                .order_by(ReviewEdit.ocr_block_id, ReviewEdit.created_at.desc(), ReviewEdit.id.desc())
            ).all():
                preloaded_latest_edits[e_row.ocr_block_id] = e_row

            for d_row in db.scalars(
                select(DocumentTextBlock).where(
                    DocumentTextBlock.version_id == version.id,
                    DocumentTextBlock.ocr_block_id.in_(target_edit_block_ids),
                )
            ).all():
                if d_row.ocr_block_id is not None:
                    preloaded_doc_blocks[d_row.ocr_block_id] = d_row

        for item in edits_list:
            blk_id = item["block_id"]
            edited_text = str(item["edited_text"])
            action = str(item.get("action") or "corrected")
            block_role = item.get("block_role")
            review_note = item.get("review_note")
            reviewer_id = item.get("reviewer_id")
            add_to_memory = bool(item.get("add_to_correction_memory", True))
            memory_scope = str(item.get("memory_scope") or "book_only")
            correction_type = item.get("correction_type")

            if action not in ALLOWED_EDIT_ACTIONS:
                raise AppError("INVALID_REVIEW_ACTION", f"Unsupported action {action!r}.", status_code=400)
            if block_role is not None and block_role not in ALLOWED_BLOCK_ROLES:
                raise AppError("INVALID_BLOCK_ROLE", f"Unsupported block_role {block_role!r}.", status_code=400)

            blk = preloaded_blocks.get(blk_id)
            if blk is None:
                raise AppError(
                    "OCR_BLOCK_NOT_FOUND",
                    f"OCR block {blk_id} not found on page {page_number}.",
                    status_code=404,
                )

            latest_edit = preloaded_latest_edits.get(blk.id)
            previous_text = latest_edit.edited_text if latest_edit else blk.raw_text

            new_edit = ReviewEdit(
                ocr_block_id=blk.id,
                previous_text=previous_text,
                edited_text=edited_text,
                action=action,
                reviewer_id=reviewer_id,
                review_note=review_note,
            )
            db.add(new_edit)
            preloaded_latest_edits[blk.id] = new_edit

            doc_block = preloaded_doc_blocks.get(blk.id)
            effective_role = (
                "ignore"
                if action == "ignored"
                else (block_role if block_role is not None else (doc_block.block_role if doc_block else "paragraph"))
            )
            if doc_block is None:
                doc_block = DocumentTextBlock(
                    version_id=version.id,
                    book_page_id=page.id,
                    ocr_block_id=blk.id,
                    final_text=edited_text,
                    reading_order=blk.reading_order if blk.reading_order is not None else blk.block_index,
                    block_role=effective_role,
                )
                db.add(doc_block)
                preloaded_doc_blocks[blk.id] = doc_block
            else:
                doc_block.final_text = edited_text
                doc_block.block_role = effective_role

            if action in ("corrected", "approved") and effective_role != "ignore":
                _maybe_record_training_sample(
                    db=db,
                    storage=storage,
                    book=book,
                    page=page,
                    block=blk,
                    verified_text=edited_text,
                    reviewer_id=reviewer_id,
                    preloaded_image=page_crop_image,
                    existing_samples_by_key=existing_samples_by_key,
                )

            # Collect per-rule positive/negative feedback without penalizing rules kept on multi-word lines.
            app_ids, rej_ids = _evaluate_auto_applied_rule_feedback(
                latest_edit,
                action=action,
                edited_text=edited_text,
            )
            batch_approved_rule_ids.extend(app_ids)
            batch_rejected_rule_ids.extend(rej_ids)

            if add_to_memory and action == "corrected" and blk.raw_text.strip() != edited_text.strip():
                extracted_pairs = extract_word_level_corrections(blk.raw_text, edited_text)
                for inc, cor, left_ctx, right_ctx in extracted_pairs:
                    is_safe, _ = is_safe_auto_memory_rule(inc, cor)
                    if not is_safe:
                        memory_skipped_noise_count += 1
                        continue
                    create_correction_memory_entry(
                        db=db,
                        incorrect_text=inc,
                        corrected_text=cor,
                        left_context=left_ctx,
                        right_context=right_ctx,
                        correction_type=correction_type,
                        scope=memory_scope,
                        book_id=book.id,
                        source_ocr_block_id=blk.id,
                        source_page_number=page.page_number,
                    )
                    memory_created_count += 1
                    if memory_scope == "book_only":
                        memory_recorded_book_only_ids.add(blk.id)

            edited_block_ids.add(blk.id)
            saved_edits_count += 1

        # Resolve primary run lightly without rebuilding suggestions or comparator matching.
        resolved_run_id = primary_run_id or _resolve_primary_run_id_for_page(db, book.id, page.id)

        if resolved_run_id is not None:
            run_blocks = list(
                db.scalars(
                    select(OCRBlock)
                    .where(
                        OCRBlock.ocr_run_id == resolved_run_id,
                        OCRBlock.book_page_id == page.id,
                    )
                    .order_by(OCRBlock.reading_order, OCRBlock.block_index)
                ).all()
            )
            run_block_ids = [b.id for b in run_blocks if b.id not in edited_block_ids]
            doc_by_block: dict[uuid.UUID, DocumentTextBlock] = {}
            latest_edit_by_block: dict[uuid.UUID, ReviewEdit] = {}
            if run_block_ids:
                for dblk in db.scalars(
                    select(DocumentTextBlock).where(
                        DocumentTextBlock.version_id == version.id,
                        DocumentTextBlock.ocr_block_id.in_(run_block_ids),
                    )
                ).all():
                    if dblk.ocr_block_id is not None:
                        doc_by_block[dblk.ocr_block_id] = dblk
                for edit_row in db.scalars(
                    select(ReviewEdit)
                    .where(ReviewEdit.ocr_block_id.in_(run_block_ids))
                    .distinct(ReviewEdit.ocr_block_id)
                    .order_by(ReviewEdit.ocr_block_id, ReviewEdit.created_at.desc(), ReviewEdit.id.desc())
                ).all():
                    latest_edit_by_block[edit_row.ocr_block_id] = edit_row

            for blk in run_blocks:
                if blk.id in edited_block_ids:
                    continue
                latest_edit = latest_edit_by_block.get(blk.id)
                doc_blk = doc_by_block.get(blk.id)
                if (latest_edit and latest_edit.action == "ignored") or (doc_blk and doc_blk.block_role == "ignore"):
                    continue
                current_txt = latest_edit.edited_text if latest_edit else blk.raw_text
                if approve_remaining_blocks and (latest_edit is None or latest_edit.action != "approved"):
                    app_ids, _ = _evaluate_auto_applied_rule_feedback(
                        latest_edit,
                        action="approved",
                        edited_text=current_txt,
                    )
                    batch_approved_rule_ids.extend(app_ids)
                    db.add(
                        ReviewEdit(
                            ocr_block_id=blk.id,
                            previous_text=current_txt,
                            edited_text=current_txt,
                            action="approved",
                            review_note="Batch page approval",
                        )
                    )
                    approved_blocks_count += 1
                    _maybe_record_training_sample(
                        db=db,
                        storage=storage,
                        book=book,
                        page=page,
                        block=blk,
                        verified_text=current_txt,
                        reviewer_id=None,
                        preloaded_image=page_crop_image,
                        existing_samples_by_key=existing_samples_by_key,
                    )
                if doc_blk is None:
                    db.add(
                        DocumentTextBlock(
                            version_id=version.id,
                            book_page_id=page.id,
                            ocr_block_id=blk.id,
                            final_text=current_txt,
                            reading_order=blk.reading_order if blk.reading_order is not None else blk.block_index,
                            block_role="paragraph",
                        )
                    )

        # Apply all collected auto-applied rule feedback in ONE batched SQL query (eliminates N+1).
        all_feedback_ids = list({*batch_approved_rule_ids, *batch_rejected_rule_ids})
        if all_feedback_ids:
            cm_by_id = {
                cm.id: cm
                for cm in db.scalars(
                    select(CorrectionMemory).where(CorrectionMemory.id.in_(all_feedback_ids))
                ).all()
            }
            for cid in batch_approved_rule_ids:
                if cid in cm_by_id:
                    cm_by_id[cid].approved_count += 1
            for cid in batch_rejected_rule_ids:
                if cid in cm_by_id:
                    cm_by_id[cid].rejected_count += 1
    finally:
        if page_crop_image is not None:
            page_crop_image.close()

    if mark_page_approved:
        page.review_status = "approved"
        db.flush()
        from src.services.calibration_service import harvest_approved_book_corrections

        harvest_approved_book_corrections(
            db,
            book,
            page_ids=[page.id],
            skip_block_ids=memory_recorded_book_only_ids or None,
        )
        remaining_unapproved = db.scalar(
            select(func.count(BookPage.id)).where(
                BookPage.book_id == book.id,
                BookPage.page_kind != "digital_text",
                BookPage.review_status != "approved",
            )
        )
        if int(remaining_unapproved or 0) == 0:
            version.status = "approved"
    elif saved_edits_count > 0 and page.review_status == "not_started":
        page.review_status = "in_review"

    db.commit()
    bump_sentence_context_epoch()
    db.refresh(page)
    log_event(
        LOGGER,
        logging.INFO,
        "Completed batch page save and approval",
        book_id=str(book.id),
        page_number=page_number,
        saved_edits_count=saved_edits_count,
        approved_blocks_count=approved_blocks_count,
        correction_memory_created_count=memory_created_count,
        correction_memory_skipped_noise_count=memory_skipped_noise_count,
        page_review_status=page.review_status,
    )
    return {
        "book_id": book.id,
        "page_number": page.page_number,
        "saved_edits_count": saved_edits_count,
        "approved_blocks_count": approved_blocks_count,
        "correction_memory_created_count": memory_created_count,
        "correction_memory_skipped_noise_count": memory_skipped_noise_count,
        "page_review_status": page.review_status,
    }
