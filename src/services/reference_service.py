"""Book-specific Reference Library service: inspect, search, filter, and promote previously corrected pages."""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, defer

from src.api.errors import AppError
from src.common.cache_state import bump_sentence_context_epoch
from src.common.logging_utils import log_event
from src.db.models import (
    Book,
    BookPage,
    CorrectionMemory,
    DocumentTextBlock,
    DocumentTextVersion,
    OCRBlock,
    OCRRun,
    ReviewEdit,
    TrainingSample,
)
from src.evaluation.metrics import normalize_nfc
from src.services.correction_service import (
    ALLOWED_SCOPES,
    _compute_active_conflicts,
    create_correction_memory_entry,
    serialize_correction_record_dict,
)

LOGGER = logging.getLogger("telugu_digitizer.services.reference")

ALLOWED_REFERENCE_FILTERS = {"all", "approved", "corrected", "has_rules", "has_training"}


def _is_hidden_candidate(cfg: dict[str, Any] | None) -> bool:
    if not isinstance(cfg, dict):
        return False
    return cfg.get("candidate_status") in ("pending_review", "rejected", "superseded")


def list_book_reference_pages(
    *,
    db: Session,
    book_id: uuid.UUID,
    query: str | None = None,
    status_filter: str = "all",
    correction_type: str | None = None,
    page_number: int | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """List and search book-specific manually corrected, approved, rule-bearing, or training-crop pages.

    Strictly isolated to ``book_id`` and executes in bounded O(1) SQL queries so 400+ page books
    remain fast. Never assumes an approved page has training crops; reports actual ``training_samples``
    counts from PostgreSQL.
    """
    if status_filter not in ALLOWED_REFERENCE_FILTERS:
        raise AppError(
            "INVALID_REFERENCE_FILTER",
            f"Unsupported reference status filter {status_filter!r}. Allowed: {sorted(ALLOWED_REFERENCE_FILTERS)}.",
            status_code=400,
        )

    book = db.get(Book, book_id)
    if book is None:
        raise AppError("BOOK_NOT_FOUND", f"Book {book_id} not found.", status_code=404)

    pages_stmt = (
        select(BookPage)
        .options(defer(BookPage.digital_text_content))
        .where(BookPage.book_id == book.id)
        .order_by(BookPage.page_number)
    )
    if page_number is not None:
        pages_stmt = pages_stmt.where(BookPage.page_number == page_number)
    pages = list(db.scalars(pages_stmt).all())
    if not pages:
        return {
            "book_id": book.id,
            "book_title": book.title,
            "total_count": 0,
            "approved_pages_count": 0,
            "corrected_pages_count": 0,
            "pages_with_rules_count": 0,
            "pages_with_training_samples_count": 0,
            "items": [],
        }

    page_ids = [p.id for p in pages]
    page_by_id = {p.id: p for p in pages}

    # 1. Determine usable non-candidate runs for this book.
    usable_run_ids = [
        r.id
        for r in db.scalars(
            select(OCRRun).where(
                OCRRun.book_id == book.id,
                OCRRun.status.in_(["completed", "partial"]),
            )
        ).all()
        if not _is_hidden_candidate(r.config)
    ]

    # 2. Fetch human-edited blocks (action='corrected' or 'approved') per page in 1 SQL query.
    edited_blocks_by_page: dict[uuid.UUID, int] = defaultdict(int)
    approved_blocks_by_page: dict[uuid.UUID, int] = defaultdict(int)
    last_edited_by_page: dict[uuid.UUID, datetime] = {}
    corrected_pairs_by_page: dict[uuid.UUID, list[tuple[int, str, str]]] = defaultdict(list)

    if usable_run_ids:
        # Load latest edit per block only for blocks on target pages that have edits.
        edit_rows = db.execute(
            select(
                OCRBlock.book_page_id,
                OCRBlock.id,
                OCRBlock.block_index,
                OCRBlock.raw_text,
                ReviewEdit.edited_text,
                ReviewEdit.action,
                ReviewEdit.created_at,
            )
            .join(OCRBlock, ReviewEdit.ocr_block_id == OCRBlock.id)
            .where(
                OCRBlock.book_page_id.in_(page_ids),
                OCRBlock.ocr_run_id.in_(usable_run_ids),
            )
            .order_by(OCRBlock.book_page_id, OCRBlock.id, ReviewEdit.created_at.asc(), ReviewEdit.id.asc())
        ).all()

        latest_per_block: dict[uuid.UUID, tuple[uuid.UUID, int, str, str, str, datetime]] = {}
        for pg_id, blk_id, blk_idx, raw_txt, ed_txt, action, created_at in edit_rows:
            latest_per_block[blk_id] = (pg_id, int(blk_idx), str(raw_txt), str(ed_txt), str(action), created_at)

        for pg_id, blk_idx, raw_txt, ed_txt, action, created_at in latest_per_block.values():
            if action == "corrected" and normalize_nfc(raw_txt).strip() != normalize_nfc(ed_txt).strip():
                edited_blocks_by_page[pg_id] += 1
                corrected_pairs_by_page[pg_id].append((blk_idx, raw_txt, ed_txt))
                prev_ts = last_edited_by_page.get(pg_id)
                if prev_ts is None or created_at > prev_ts:
                    last_edited_by_page[pg_id] = created_at
            elif action == "approved":
                approved_blocks_by_page[pg_id] += 1
                if normalize_nfc(raw_txt).strip() != normalize_nfc(ed_txt).strip():
                    edited_blocks_by_page[pg_id] += 1
                    corrected_pairs_by_page[pg_id].append((blk_idx, raw_txt, ed_txt))
                prev_ts = last_edited_by_page.get(pg_id)
                if prev_ts is None or created_at > prev_ts:
                    last_edited_by_page[pg_id] = created_at

    # 3. Also load approved DocumentTextBlocks if query search is active (so unchanged approved text is searchable).
    q_nfc = normalize_nfc(query).strip() if query and query.strip() else ""
    q_lower = q_nfc.lower()
    doc_texts_by_page: dict[uuid.UUID, list[tuple[int, str]]] = defaultdict(list)
    if q_nfc:
        draft_ver = db.scalars(
            select(DocumentTextVersion)
            .where(
                DocumentTextVersion.book_id == book.id,
                DocumentTextVersion.origin == "human_approved",
            )
            .order_by(DocumentTextVersion.version_number.desc())
        ).first()
        if draft_ver is not None:
            for pg_id, r_ord, final_txt in db.execute(
                select(
                    DocumentTextBlock.book_page_id,
                    DocumentTextBlock.reading_order,
                    DocumentTextBlock.final_text,
                )
                .where(
                    DocumentTextBlock.version_id == draft_ver.id,
                    DocumentTextBlock.book_page_id.in_(page_ids),
                    DocumentTextBlock.block_role != "ignore",
                )
                .order_by(DocumentTextBlock.book_page_id, DocumentTextBlock.reading_order)
            ).all():
                if final_txt:
                    doc_texts_by_page[pg_id].append((int(r_ord), str(final_txt)))

    # 4. Load book-scoped CorrectionMemory rules grouped by source_page_number.
    rules_by_page_num: dict[int, list[CorrectionMemory]] = defaultdict(list)
    for cm in db.scalars(
        select(CorrectionMemory).where(
            CorrectionMemory.book_id == book.id,
            CorrectionMemory.status == "active",
            CorrectionMemory.source_page_number.is_not(None),
        )
    ).all():
        if cm.source_page_number is not None:
            rules_by_page_num[int(cm.source_page_number)].append(cm)

    # 5. Load actual TrainingSample counts per page (never conflated with approval status).
    training_crops_by_page: dict[uuid.UUID, int] = {
        pg_id: int(cnt)
        for pg_id, cnt in db.execute(
            select(TrainingSample.book_page_id, func.count(TrainingSample.id))
            .where(
                TrainingSample.book_id == book.id,
                TrainingSample.book_page_id.in_(page_ids),
                TrainingSample.allowed_for_training.is_(True),
            )
            .group_by(TrainingSample.book_page_id)
        ).all()
    }

    # Build qualifying reference entries and summary counters.
    approved_pages_count = 0
    corrected_pages_count = 0
    pages_with_rules_count = 0
    pages_with_training_count = 0
    matched_items: list[dict[str, Any]] = []

    for p in pages:
        edited_cnt = edited_blocks_by_page.get(p.id, 0)
        approved_blk_cnt = approved_blocks_by_page.get(p.id, 0)
        page_rules = rules_by_page_num.get(p.page_number, [])
        rules_cnt = len(page_rules)
        crops_cnt = training_crops_by_page.get(p.id, 0)
        is_approved = p.review_status == "approved"
        has_manual_corr = edited_cnt > 0
        has_rules = rules_cnt > 0
        has_training = crops_cnt > 0

        if not (is_approved or has_manual_corr or has_rules or has_training):
            continue

        if is_approved:
            approved_pages_count += 1
        if has_manual_corr:
            corrected_pages_count += 1
        if has_rules:
            pages_with_rules_count += 1
        if has_training:
            pages_with_training_count += 1

        # Apply status filter.
        if status_filter == "approved" and not is_approved:
            continue
        if status_filter == "corrected" and not has_manual_corr:
            continue
        if status_filter == "has_rules" and not has_rules:
            continue
        if status_filter == "has_training" and not has_training:
            continue

        # Apply correction_type filter.
        if correction_type and correction_type.strip():
            ct_target = correction_type.strip()
            if not any((r.correction_type or "") == ct_target for r in page_rules):
                continue

        # Build snippets & apply Telugu text search if query supplied.
        snippets: list[dict[str, Any]] = []
        if q_nfc:
            seen_snip_idx: set[int] = set()
            for blk_idx, raw_t, cor_t in sorted(corrected_pairs_by_page.get(p.id, []), key=lambda x: x[0]):
                if q_lower in normalize_nfc(cor_t).lower() or q_lower in normalize_nfc(raw_t).lower():
                    snippets.append(
                        {
                            "block_index": blk_idx,
                            "raw_text": raw_t,
                            "corrected_text": cor_t,
                            "source": "correction",
                        }
                    )
                    seen_snip_idx.add(blk_idx)
                    if len(snippets) >= 3:
                        break
            if len(snippets) < 3:
                for cm in page_rules:
                    if (
                        q_lower in normalize_nfc(cm.corrected_text).lower()
                        or q_lower in normalize_nfc(cm.incorrect_text).lower()
                    ):
                        snippets.append(
                            {
                                "block_index": -1,
                                "raw_text": cm.incorrect_text,
                                "corrected_text": cm.corrected_text,
                                "source": "rule",
                            }
                        )
                        if len(snippets) >= 3:
                            break
            if len(snippets) < 3:
                for r_ord, final_t in doc_texts_by_page.get(p.id, []):
                    if r_ord in seen_snip_idx:
                        continue
                    if q_lower in normalize_nfc(final_t).lower():
                        snippets.append(
                            {
                                "block_index": r_ord,
                                "raw_text": final_t,
                                "corrected_text": final_t,
                                "source": "approved_text",
                            }
                        )
                        if len(snippets) >= 3:
                            break
            if not snippets:
                continue
        else:
            # Show up to 2 sample manual corrections as quick preview snippets.
            for blk_idx, raw_t, cor_t in sorted(corrected_pairs_by_page.get(p.id, []), key=lambda x: x[0])[:2]:
                snippets.append(
                    {
                        "block_index": blk_idx,
                        "raw_text": raw_t,
                        "corrected_text": cor_t,
                        "source": "correction",
                    }
                )

        rule_types = sorted({r.correction_type for r in page_rules if r.correction_type})
        matched_items.append(
            {
                "page_id": p.id,
                "page_number": p.page_number,
                "page_kind": p.page_kind,
                "review_status": p.review_status,
                "is_approved": is_approved,
                "edited_blocks_count": edited_cnt,
                "approved_blocks_count": approved_blk_cnt,
                "learned_rules_count": rules_cnt,
                "training_crops_count": crops_cnt,
                "has_training_samples": has_training,
                "correction_types": rule_types,
                "matched_snippets": snippets,
                "last_edited_at": last_edited_by_page.get(p.id),
            }
        )

    total_count = len(matched_items)
    safe_limit = max(1, min(int(limit), 200))
    safe_offset = max(0, int(offset))
    page_slice = matched_items[safe_offset : safe_offset + safe_limit]

    return {
        "book_id": book.id,
        "book_title": book.title,
        "total_count": total_count,
        "approved_pages_count": approved_pages_count,
        "corrected_pages_count": corrected_pages_count,
        "pages_with_rules_count": pages_with_rules_count,
        "pages_with_training_samples_count": pages_with_training_count,
        "items": page_slice,
    }


def get_book_reference_page_detail(
    *,
    db: Session,
    book_id: uuid.UUID,
    page_number: int,
) -> dict[str, Any]:
    """Return a read-only reference snapshot for one page of a book, including diff, rules, and training crops."""
    from src.services.review_service import get_page_review_payload

    review = get_page_review_payload(
        db=db,
        book_id=book_id,
        page_number=page_number,
    )
    book = db.get(Book, book_id)
    if book is None:
        raise AppError("BOOK_NOT_FOUND", f"Book {book_id} not found.", status_code=404)

    page_id = review["page_id"]
    block_ids = [b["block_id"] for b in review["blocks"]]

    # Exact TrainingSample lookup for this page's blocks (never assumes approved == training crop).
    training_keys = set(
        db.scalars(
            select(TrainingSample.image_crop_storage_key).where(
                TrainingSample.book_id == book.id,
                TrainingSample.book_page_id == page_id,
                TrainingSample.allowed_for_training.is_(True),
            )
        ).all()
    )

    ref_blocks: list[dict[str, Any]] = []
    edited_count = 0
    for blk in review["blocks"]:
        crop_key = f"training_crops/{book.id}/{blk['block_id']}.png"
        has_crop = crop_key in training_keys
        if blk["is_edited"]:
            edited_count += 1
        ref_blocks.append(
            {
                "block_id": blk["block_id"],
                "block_index": blk["block_index"],
                "block_role": blk.get("block_role", "paragraph"),
                "raw_text": blk["raw_text"],
                "current_text": blk["current_text"],
                "is_edited": blk["is_edited"],
                "latest_action": blk["latest_action"],
                "confidence": blk["confidence"],
                "auto_applied_flag": blk.get("auto_applied_flag", False),
                "auto_applied_rules": blk.get("auto_applied_rules", []),
                "has_training_sample": has_crop,
                "edit_history": blk.get("edit_history", []),
            }
        )

    # Book-scoped learned rules associated with this page.
    rules_rows = list(
        db.scalars(
            select(CorrectionMemory)
            .where(
                CorrectionMemory.book_id == book.id,
                CorrectionMemory.status != "superseded",
                (
                    (CorrectionMemory.source_page_number == page_number)
                    | (CorrectionMemory.source_ocr_block_id.in_(block_ids) if block_ids else False)
                ),
            )
            .order_by(CorrectionMemory.created_at.desc())
        ).all()
    )
    conflict_idx = _compute_active_conflicts(db, language_code=book.language_code, book_id=book.id)
    book_titles = {book.id: book.title}
    learned_rules = [
        serialize_correction_record_dict(r, targets_by_norm=conflict_idx, book_titles=book_titles)
        for r in rules_rows
    ]

    return {
        "book_id": book.id,
        "book_title": book.title,
        "page_id": page_id,
        "page_number": page_number,
        "page_count": book.page_count,
        "page_kind": review["page_kind"],
        "width_px": review["width_px"],
        "height_px": review["height_px"],
        "review_status": review["review_status"],
        "primary_run_id": review["primary_run_id"],
        "primary_engine": review["primary_engine"],
        "primary_model_id": review["primary_model_id"],
        "digital_text_content": review["digital_text_content"],
        "edited_blocks_count": edited_count,
        "training_crops_count": len(training_keys),
        "has_training_samples": len(training_keys) > 0,
        "blocks": ref_blocks,
        "learned_rules": learned_rules,
    }


def promote_reference_correction(
    *,
    db: Session,
    book_id: uuid.UUID,
    incorrect_text: str,
    corrected_text: str,
    left_context: str | None = None,
    right_context: str | None = None,
    scope: str = "book_only",
    correction_type: str | None = None,
    source_page_number: int | None = None,
    source_ocr_block_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Explicitly promote a verified correction into book-specific (or global) Correction Memory."""
    book = db.get(Book, book_id)
    if book is None:
        raise AppError("BOOK_NOT_FOUND", f"Book {book_id} not found.", status_code=404)
    if scope not in ALLOWED_SCOPES:
        raise AppError("INVALID_CORRECTION_SCOPE", f"Unsupported scope {scope!r}.", status_code=400)

    entry = create_correction_memory_entry(
        db=db,
        incorrect_text=incorrect_text,
        corrected_text=corrected_text,
        left_context=left_context,
        right_context=right_context,
        correction_type=correction_type,
        scope=scope,
        book_id=book.id,
        source_ocr_block_id=source_ocr_block_id,
        source_page_number=source_page_number,
        language_code=book.language_code,
    )
    db.commit()
    bump_sentence_context_epoch()
    db.refresh(entry)
    log_event(
        LOGGER,
        logging.INFO,
        "Explicitly promoted reference correction to memory",
        book_id=str(book.id),
        correction_id=str(entry.id),
        scope=scope,
        source_page_number=source_page_number,
    )
    conflict_idx = _compute_active_conflicts(db, language_code=book.language_code, book_id=book.id)
    return serialize_correction_record_dict(
        entry,
        targets_by_norm=conflict_idx,
        book_titles={book.id: book.title},
    )
