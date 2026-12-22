"""OCR Calibration phase orchestration, word/pattern learning, and safe remaining-page auto-application."""

from __future__ import annotations

import difflib
import logging
import re
import threading
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.orm import Session

from src.api.errors import AppError
from src.common.cache_state import bump_sentence_context_epoch, current_sentence_context_epoch
from src.common.logging_utils import log_event
from src.core.config import AppSettings
from src.db.models import (
    Book,
    BookPage,
    CorrectionMemory,
    DocumentTextBlock,
    DocumentTextVersion,
    OCRBlock,
    OCRRun,
    ReviewEdit,
)
from src.evaluation.metrics import normalize_nfc
from src.services.ocr_service import is_hidden_candidate_run
from src.services.correction_service import (
    CachedCorrectionRule,
    _context_score,
    _strip_edge_punctuation,
    build_replacement_span,
    build_suggestion_index,
    classify_unit_type,
    compute_reliability_score,
    create_correction_memory_entry,
    extract_word_level_corrections,
    is_safe_auto_memory_rule,
    normalize_lookup_form,
    strip_telugu_joiners_for_lookup,
)

LOGGER = logging.getLogger("telugu_digitizer.services.calibration")

ALLOWED_PROCESSING_STATES = {
    "uploaded",
    "calibration_pending",
    "calibration_processing",
    "calibration_review",
    "calibration_completed",
    "remaining_processing",
    "review_in_progress",
    "completed",
    "paused",
}

_SPLIT_KEEP_WS_RE = re.compile(r"(\s+)")
_TELUGU_WORD_RE = re.compile(r"^[\u0C00-\u0C63\u0C78-\u0C7F\u200C\u200D]+$")
_PAREN_TELUGU_CONS_RE = re.compile(r"\(([\u0C15-\u0C39])")
_MIDWORD_PAREN_TELUGU_CONS_RE = re.compile(r"(?<=[\u0C00-\u0C7F])\(([\u0C15-\u0C39])")


@dataclass
class BookLanguageProfile:
    """Book-specific language knowledge derived strictly from human-approved pages & book rules."""

    book_id: uuid.UUID
    approved_page_numbers: set[int] = field(default_factory=set)
    book_vocab: Counter[str] = field(default_factory=Counter)
    vocab_by_lookup: dict[str, str] = field(default_factory=dict)
    left_bigrams: Counter[tuple[str, str]] = field(default_factory=Counter)
    right_bigrams: Counter[tuple[str, str]] = field(default_factory=Counter)

    def add_verified_text(self, text: str, *, weight: int = 1) -> None:
        raw_tokens = normalize_nfc(text).split()
        cleaned: list[tuple[str, str]] = []
        for raw in raw_tokens:
            _, core, _ = _strip_edge_punctuation(raw)
            if core and _TELUGU_WORD_RE.fullmatch(core):
                key = strip_telugu_joiners_for_lookup(core)
                if key:
                    cleaned.append((core, key))
        for idx, (core, key) in enumerate(cleaned):
            self.book_vocab[core] += weight
            prev_best = self.vocab_by_lookup.get(key)
            if prev_best is None or self.book_vocab[core] > self.book_vocab[prev_best]:
                self.vocab_by_lookup[key] = core
            if idx > 0:
                self.left_bigrams[(cleaned[idx - 1][1], key)] += weight
            if idx + 1 < len(cleaned):
                self.right_bigrams[(key, cleaned[idx + 1][1])] += weight

    def has_word(self, word: str) -> bool:
        if not word:
            return False
        nfc = normalize_nfc(word).strip()
        if nfc in self.book_vocab:
            return True
        return strip_telugu_joiners_for_lookup(nfc) in self.vocab_by_lookup

    def lookup_word(self, word: str) -> str | None:
        if not word:
            return None
        nfc = normalize_nfc(word).strip()
        if nfc in self.book_vocab:
            return nfc
        return self.vocab_by_lookup.get(strip_telugu_joiners_for_lookup(nfc))

    def bigram_support(
        self,
        prev_tok: str | None,
        word: str,
        next_tok: str | None,
    ) -> int:
        key = strip_telugu_joiners_for_lookup(normalize_lookup_form(word))
        if not key:
            return 0
        hits = 0
        if prev_tok:
            p_key = strip_telugu_joiners_for_lookup(normalize_lookup_form(prev_tok))
            if p_key:
                hits += self.left_bigrams.get((p_key, key), 0)
        if next_tok:
            n_key = strip_telugu_joiners_for_lookup(normalize_lookup_form(next_tok))
            if n_key:
                hits += self.right_bigrams.get((key, n_key), 0)
        return hits


_BOOK_PROFILE_LOCK = threading.Lock()
_BOOK_PROFILE_CACHE: dict[tuple[str, str, str], tuple[tuple[Any, ...], BookLanguageProfile]] = {}
_MAX_CACHED_BOOK_PROFILES = 32


@dataclass
class BookLearningContext:
    """Precomputed book-isolated learning bundle reused across pages of an OCR run or reapply pass."""

    book_id: uuid.UUID
    language_code: str
    signature: tuple[Any, ...]
    active_entries: list[CachedCorrectionRule]
    by_incorrect: dict[str, list[Any]]
    book_profile: BookLanguageProfile
    book_char_patterns: list[dict[str, Any]]
    lexicon: Any | None


def _book_learning_signature(
    db: Session,
    book_id: uuid.UUID,
    language_code: str,
) -> tuple[Any, ...]:
    """Compute a fast sub-millisecond freshness signature for a book's approved pages & learned rules."""
    approved_cnt, approved_sum = db.execute(
        select(
            func.count(BookPage.id),
            func.coalesce(func.sum(BookPage.page_number), 0),
        ).where(
            BookPage.book_id == book_id,
            BookPage.review_status == "approved",
        )
    ).one()
    edit_cnt, max_edit_ts = db.execute(
        select(
            func.count(ReviewEdit.id),
            func.max(ReviewEdit.created_at),
        )
        .join(OCRBlock, ReviewEdit.ocr_block_id == OCRBlock.id)
        .join(BookPage, OCRBlock.book_page_id == BookPage.id)
        .where(
            BookPage.book_id == book_id,
            BookPage.review_status == "approved",
        )
    ).one()
    rule_cnt, sum_app, sum_rej, max_upd = db.execute(
        select(
            func.count(CorrectionMemory.id),
            func.coalesce(func.sum(CorrectionMemory.approved_count), 0),
            func.coalesce(func.sum(CorrectionMemory.rejected_count), 0),
            func.max(CorrectionMemory.updated_at),
        ).where(
            CorrectionMemory.language_code == language_code,
            CorrectionMemory.book_id == book_id,
            CorrectionMemory.scope == "book_only",
            CorrectionMemory.status == "active",
        )
    ).one()
    return (
        current_sentence_context_epoch(),
        int(approved_cnt or 0),
        int(approved_sum or 0),
        int(edit_cnt or 0),
        max_edit_ts.isoformat() if max_edit_ts is not None else "",
        int(rule_cnt or 0),
        int(sum_app or 0),
        int(sum_rej or 0),
        max_upd.isoformat() if max_upd is not None else "",
    )


def _acquire_book_harvest_lock(db: Session, book_id: uuid.UUID) -> None:
    """Serialize concurrent per-book correction harvesting on PostgreSQL via transaction advisory lock."""
    bind = db.get_bind()
    if bind is None or getattr(bind.dialect, "name", "") != "postgresql":
        return
    try:
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"telugu_digitizer:harvest:{book_id}"},
        )
    except Exception:
        # Never break non-PG / restricted test connections.
        pass


def build_book_language_profile(
    db: Session,
    book: Book,
    *,
    use_cache: bool = True,
    signature_override: tuple[Any, ...] | None = None,
) -> BookLanguageProfile:
    """Build or return a signature-cached per-book vocabulary & bigram profile strictly from approved pages & book rules.

    Never includes unapproved draft pages, unvalidated ``auto_applied`` blocks, or data from
    other books.
    """
    bind = db.get_bind()
    bind_key = str(getattr(bind, "url", "")) if bind is not None else ""
    cache_key = (bind_key, str(book.id), book.language_code)
    signature = (
        signature_override
        if signature_override is not None
        else _book_learning_signature(db, book.id, book.language_code)
    )
    if use_cache:
        with _BOOK_PROFILE_LOCK:
            cached = _BOOK_PROFILE_CACHE.get(cache_key)
            if cached is not None and cached[0] == signature:
                return cached[1]

    profile = BookLanguageProfile(book_id=book.id)

    approved_pages = list(
        db.scalars(
            select(BookPage)
            .where(
                BookPage.book_id == book.id,
                BookPage.review_status == "approved",
            )
            .order_by(BookPage.page_number)
        ).all()
    )
    if approved_pages:
        profile.approved_page_numbers = {p.page_number for p in approved_pages}
        page_ids = [p.id for p in approved_pages]

        usable_run_ids = [
            r.id
            for r in db.scalars(
                select(OCRRun).where(
                    OCRRun.book_id == book.id,
                    OCRRun.status.in_(["completed", "partial"]),
                )
            ).all()
            if not is_hidden_candidate_run(r.config)
        ]
        blocks = (
            list(
                db.scalars(
                    select(OCRBlock)
                    .where(
                        OCRBlock.book_page_id.in_(page_ids),
                        OCRBlock.ocr_run_id.in_(usable_run_ids),
                    )
                    .order_by(OCRBlock.book_page_id, OCRBlock.reading_order, OCRBlock.block_index)
                ).all()
            )
            if usable_run_ids
            else []
        )
        if blocks:
            block_ids = [b.id for b in blocks]
            latest_edit_by_block: dict[uuid.UUID, ReviewEdit] = {}
            for edit in db.scalars(
                select(ReviewEdit)
                .where(ReviewEdit.ocr_block_id.in_(block_ids))
                .order_by(ReviewEdit.created_at.asc(), ReviewEdit.id.asc())
            ).all():
                latest_edit_by_block[edit.ocr_block_id] = edit

            # Group blocks by (page_id, ocr_run_id) and pick the single human-reviewed/best run per page.
            by_page_run: dict[uuid.UUID, dict[uuid.UUID, list[OCRBlock]]] = defaultdict(lambda: defaultdict(list))
            for blk in blocks:
                by_page_run[blk.book_page_id][blk.ocr_run_id].append(blk)

            for page_id, per_run in by_page_run.items():
                _ = page_id
                best_run_blocks = max(
                    per_run.values(),
                    key=lambda blks: (
                        sum(
                            1
                            for b in blks
                            if (ed := latest_edit_by_block.get(b.id)) is not None
                            and ed.action in ("corrected", "approved")
                        ),
                        len(blks),
                    ),
                )
                for blk in best_run_blocks:
                    latest = latest_edit_by_block.get(blk.id)
                    if latest is not None:
                        if latest.action in ("ignored", "auto_applied"):
                            # Ignored lines or unvalidated auto_applied lines are never authoritative.
                            continue
                        verified_txt = latest.edited_text
                    else:
                        # Page was explicitly marked approved with this OCR text unchanged.
                        verified_txt = blk.raw_text
                    if verified_txt and verified_txt.strip():
                        profile.add_verified_text(verified_txt, weight=2)

    # Also incorporate verified target words & contexts from active book_only rules for this book.
    book_rules = list(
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
    for rule in book_rules:
        weight = max(1, int(rule.approved_count))
        profile.add_verified_text(rule.corrected_text, weight=weight)
        cor_tokens = [
            strip_telugu_joiners_for_lookup(_strip_edge_punctuation(t)[1])
            for t in normalize_nfc(rule.corrected_text).split()
            if _TELUGU_WORD_RE.fullmatch(_strip_edge_punctuation(t)[1])
        ]
        if cor_tokens:
            if rule.left_context:
                l_toks = [
                    strip_telugu_joiners_for_lookup(_strip_edge_punctuation(t)[1])
                    for t in normalize_nfc(rule.left_context).split()
                    if _TELUGU_WORD_RE.fullmatch(_strip_edge_punctuation(t)[1])
                ]
                if l_toks:
                    profile.left_bigrams[(l_toks[-1], cor_tokens[0])] += weight
            if rule.right_context:
                r_toks = [
                    strip_telugu_joiners_for_lookup(_strip_edge_punctuation(t)[1])
                    for t in normalize_nfc(rule.right_context).split()
                    if _TELUGU_WORD_RE.fullmatch(_strip_edge_punctuation(t)[1])
                ]
                if r_toks:
                    profile.right_bigrams[(cor_tokens[-1], r_toks[0])] += weight

    if use_cache:
        with _BOOK_PROFILE_LOCK:
            if len(_BOOK_PROFILE_CACHE) >= _MAX_CACHED_BOOK_PROFILES and cache_key not in _BOOK_PROFILE_CACHE:
                oldest_key = next(iter(_BOOK_PROFILE_CACHE))
                _BOOK_PROFILE_CACHE.pop(oldest_key, None)
            _BOOK_PROFILE_CACHE[cache_key] = (signature, profile)

    return profile


def build_book_learning_context(
    db: Session,
    book: Book,
    *,
    lexicon_path: Path | None = None,
    previous_context: BookLearningContext | None = None,
) -> BookLearningContext | None:
    """Build or refresh a reusable book-isolated learning context when the book's DB signature changes."""
    signature = _book_learning_signature(db, book.id, book.language_code)
    if (
        previous_context is not None
        and previous_context.book_id == book.id
        and previous_context.language_code == book.language_code
        and previous_context.signature == signature
    ):
        return previous_context

    raw_entries = list(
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
    if not raw_entries:
        return None

    active_entries = [
        CachedCorrectionRule(
            id=r.id,
            language_code=r.language_code,
            incorrect_text=r.incorrect_text,
            normalized_incorrect=r.normalized_incorrect,
            corrected_text=r.corrected_text,
            left_context=r.left_context,
            right_context=r.right_context,
            correction_type=r.correction_type,
            unit_type=r.unit_type,
            scope=r.scope,
            book_id=r.book_id,
            status=r.status,
            approved_count=int(r.approved_count),
            rejected_count=int(r.rejected_count),
        )
        for r in raw_entries
    ]
    by_incorrect, _books_by_pair = build_suggestion_index(active_entries, book.id, include_global=False)
    if not by_incorrect:
        return None

    book_profile = build_book_language_profile(
        db,
        book,
        use_cache=True,
        signature_override=signature,
    )

    lexicon = previous_context.lexicon if previous_context is not None else None
    if lexicon is None:
        try:
            from src.services.lexicon_service import get_telugu_lexicon

            lexicon = get_telugu_lexicon(lexicon_path)
        except Exception:
            lexicon = None

    book_char_patterns = extract_recurring_char_patterns(
        [(e.incorrect_text, e.corrected_text) for e in active_entries],
        min_distinct_words=2,
    )
    return BookLearningContext(
        book_id=book.id,
        language_code=book.language_code,
        signature=signature,
        active_entries=active_entries,
        by_incorrect=by_incorrect,
        book_profile=book_profile,
        book_char_patterns=book_char_patterns,
        lexicon=lexicon,
    )


def book_has_learned_knowledge(db: Session, book_id: uuid.UUID) -> bool:
    """Return True when the book has approved reference pages or active book-specific rules."""
    approved_cnt = db.scalar(
        select(func.count(BookPage.id)).where(
            BookPage.book_id == book_id,
            BookPage.review_status == "approved",
        )
    )
    if int(approved_cnt or 0) > 0:
        return True
    rule_cnt = db.scalar(
        select(func.count(CorrectionMemory.id)).where(
            CorrectionMemory.book_id == book_id,
            CorrectionMemory.scope == "book_only",
            CorrectionMemory.status == "active",
            CorrectionMemory.approved_count > CorrectionMemory.rejected_count,
            CorrectionMemory.rejected_count == 0,
        )
    )
    return int(rule_cnt or 0) > 0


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


def validate_calibration_config(
    *,
    page_count: int,
    start_page: int,
    calibration_page_count: int,
    end_page: int | None = None,
) -> tuple[int, int, int, int]:
    """Validate PDF starting page, calibration count, and optional ending page.

    Returns ``(start_page, calibration_page_count, calibration_range_end, effective_end_page)``.
    """
    if page_count <= 0:
        raise AppError("EMPTY_BOOK", "Book has no pages.", status_code=400)
    if start_page < 1 or start_page > page_count:
        raise AppError(
            "INVALID_CALIBRATION_START_PAGE",
            f"PDF starting page must be between 1 and {page_count} (got {start_page}).",
            status_code=400,
        )
    if calibration_page_count < 1:
        raise AppError(
            "INVALID_CALIBRATION_PAGE_COUNT",
            "Calibration page count must be at least 1.",
            status_code=400,
        )
    cal_end = start_page + calibration_page_count - 1
    if cal_end > page_count:
        max_allowed = page_count - start_page + 1
        raise AppError(
            "CALIBRATION_RANGE_EXCEEDS_BOOK",
            f"Calibration range PDF pages {start_page}–{cal_end} exceeds total PDF pages ({page_count}). "
            f"Maximum calibration pages from page {start_page} is {max_allowed}.",
            status_code=400,
        )
    eff_end = page_count if end_page is None else int(end_page)
    if eff_end < cal_end or eff_end > page_count:
        raise AppError(
            "INVALID_END_PAGE",
            f"Ending PDF page must be between {cal_end} and {page_count} (got {eff_end}).",
            status_code=400,
        )
    return start_page, calibration_page_count, cal_end, eff_end


def extract_recurring_char_patterns(
    word_pairs: list[tuple[str, str]],
    *,
    min_distinct_words: int = 2,
) -> list[dict[str, Any]]:
    """Extract recurring compact Telugu character/diacritic confusion patterns across distinct calibrated words.

    Also detects the classic Telugu print OCR transposition where a left-side Ra-vattu ('్ర')
    is misread as an ASCII open parenthesis before the consonant: '(C' -> 'C్ర' (e.g., '(పధమాశ్వాసము'
    -> 'ప్రధమాశ్వాసము', 'మా(తం' -> 'మాత్రం').
    """
    words_by_pattern: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    paren_ra_vattu_examples: set[tuple[str, str]] = set()

    for raw_inc, raw_cor in word_pairs:
        inc = normalize_nfc(raw_inc).strip()
        cor = normalize_nfc(raw_cor).strip()
        if not inc or not cor or inc == cor or " " in inc or " " in cor:
            continue

        # Detect Telugu '(C' -> 'C్ర' transposition (e.g., '(పతిలో -> ప్రతిలో', 'మా(తం -> మాత్రం').
        if "(" in inc and "\u0C4D\u0C30" in cor and "(" not in cor and _PAREN_TELUGU_CONS_RE.search(inc):
            transformed = _PAREN_TELUGU_CONS_RE.sub(lambda m: f"{m.group(1)}\u0C4D\u0C30", inc)
            if transformed == cor or difflib.SequenceMatcher(None, transformed, cor).ratio() > difflib.SequenceMatcher(
                None, inc, cor
            ).ratio() + 0.08:
                paren_ra_vattu_examples.add((inc, cor))

        matcher = difflib.SequenceMatcher(None, inc, cor)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag != "replace":
                continue
            src_seg = inc[i1:i2]
            dst_seg = cor[j1:j2]
            if 1 <= len(src_seg) <= 2 and 1 <= len(dst_seg) <= 2 and src_seg != dst_seg:
                words_by_pattern[(src_seg, dst_seg)].add((inc, cor))

    patterns: list[dict[str, Any]] = []
    if len(paren_ra_vattu_examples) >= min_distinct_words:
        patterns.append(
            {
                "from_seq": "( + consonant",
                "to_seq": "consonant + ్ర",
                "pattern_kind": "paren_ra_vattu",
                "occurrences": len(paren_ra_vattu_examples),
                "examples": [f"{a} → {b}" for a, b in sorted(paren_ra_vattu_examples)[:4]],
            }
        )
    for (src_seg, dst_seg), examples in words_by_pattern.items():
        if len(examples) >= min_distinct_words:
            patterns.append(
                {
                    "from_seq": src_seg,
                    "to_seq": dst_seg,
                    "occurrences": len(examples),
                    "examples": [f"{a} → {b}" for a, b in sorted(examples)[:4]],
                }
            )
    patterns.sort(key=lambda item: (-item["occurrences"], item["from_seq"]))
    return patterns


def _infer_initial_calibration_from_runs(
    runs: list[OCRRun],
) -> tuple[int | None, int | None]:
    """Infer an initial 1..N (N <= 10) sample/test run as a legacy calibration batch."""
    for r in reversed(runs):
        if r.status not in ("completed", "partial"):
            continue
        cfg = r.config or {}
        if cfg.get("run_phase") == "page_reprocess" or is_hidden_candidate_run(cfg):
            continue
        cfg_start = cfg.get("start_page")
        cfg_end = cfg.get("end_page")
        if (
            isinstance(cfg_start, int)
            and isinstance(cfg_end, int)
            and cfg_start == 1
            and 1 <= cfg_end <= 10
        ):
            return cfg_start, cfg_end - cfg_start + 1
    return None, None


def _first_uncovered_page_in_range(
    db: Session,
    book_id: uuid.UUID,
    range_start: int,
    range_end: int,
) -> tuple[int | None, int]:
    """Find the first page in [range_start, range_end] without OCR blocks (or digital text).

    Returns ``(first_uncovered_page, uncovered_count)``. When no pages in the range
    have been OCR'd yet, returns ``(range_start, range_end - range_start + 1)``.
    """
    if range_start > range_end:
        return None, 0

    usable_run_ids = [
        r.id
        for r in db.scalars(
            select(OCRRun).where(
                OCRRun.book_id == book_id,
                OCRRun.status.in_(["completed", "partial"]),
            )
        ).all()
        if not is_hidden_candidate_run(r.config)
    ]
    ocred_pages = (
        set(
            db.scalars(
                select(BookPage.page_number)
                .join(OCRBlock, OCRBlock.book_page_id == BookPage.id)
                .where(
                    BookPage.book_id == book_id,
                    BookPage.page_number >= range_start,
                    BookPage.page_number <= range_end,
                    OCRBlock.ocr_run_id.in_(usable_run_ids),
                )
                .distinct()
            ).all()
        )
        if usable_run_ids
        else set()
    )
    if not ocred_pages:
        return range_start, range_end - range_start + 1

    digital_pages = set(
        db.scalars(
            select(BookPage.page_number).where(
                BookPage.book_id == book_id,
                BookPage.page_number >= range_start,
                BookPage.page_number <= range_end,
                BookPage.page_kind == "digital_text",
            )
        ).all()
    )
    covered = ocred_pages | digital_pages
    uncovered = [p for p in range(range_start, range_end + 1) if p not in covered]
    if not uncovered:
        return None, 0
    return uncovered[0], len(uncovered)


def derive_book_processing_state(
    db: Session,
    book: Book,
    *,
    runs: list[OCRRun] | None = None,
    approved_pages_count: int | None = None,
) -> str:
    """Derive the accurate live processing state for a book from persisted settings, OCR runs, and approvals."""
    book_runs = [
        r
        for r in (
            runs
            if runs is not None
            else list(
                db.scalars(
                    select(OCRRun).where(OCRRun.book_id == book.id).order_by(OCRRun.created_at.desc())
                ).all()
            )
        )
        if (r.config or {}).get("run_phase") != "page_reprocess" and not is_hidden_candidate_run(r.config)
    ]
    active_runs = [r for r in book_runs if r.status in ("running", "queued")]
    if active_runs:
        for run in active_runs:
            phase = str((run.config or {}).get("run_phase") or "")
            if phase == "calibration":
                return "calibration_processing"
            if phase == "remaining":
                return "remaining_processing"
        if book.calibration_start_page and not book.calibration_completed_at:
            return "calibration_processing"
        return "remaining_processing"

    # Respect explicit paused state when no job is actively running.
    if book.processing_state == "paused":
        return "paused"

    # Check page approvals across configured book range (or entire book if unconfigured).
    start_p = book.calibration_start_page or 1
    end_p = book.calibration_end_page or book.page_count
    total_target_pages = max(1, end_p - start_p + 1)
    if (
        approved_pages_count is not None
        and start_p == 1
        and end_p == book.page_count
    ):
        approved_target = int(approved_pages_count)
    else:
        approved_target = int(
            db.scalar(
                select(func.count(BookPage.id)).where(
                    BookPage.book_id == book.id,
                    BookPage.page_number >= start_p,
                    BookPage.page_number <= end_p,
                    BookPage.review_status == "approved",
                )
            )
            or 0
        )
    if approved_target >= total_target_pages:
        return "completed"

    usable_runs = [r for r in book_runs if r.status in ("completed", "partial")]
    if not usable_runs:
        if book.calibration_start_page is not None:
            return "calibration_pending"
        return "uploaded"

    # Calibration configured or inferred from initial test batch: distinguish states.
    cal_s = book.calibration_start_page
    cal_c = book.calibration_page_count
    if cal_s is None:
        cal_s, cal_c = _infer_initial_calibration_from_runs(usable_runs)

    if cal_s is not None and cal_c is not None:
        cal_end = min(book.page_count, cal_s + cal_c - 1)
        has_remaining_run = any(
            str((r.config or {}).get("run_phase") or "") == "remaining"
            or (
                isinstance((r.config or {}).get("end_page"), int)
                and int((r.config or {})["end_page"]) > cal_end
            )
            for r in usable_runs
        )
        if has_remaining_run:
            return "review_in_progress"
        if book.calibration_completed_at is not None:
            return "calibration_completed"
        return "calibration_review"

    return "review_in_progress"


def get_book_calibration_status(db: Session, book_id: uuid.UUID) -> dict[str, Any]:
    """Return full calibration configuration, learned rules stats, and remaining-page metadata for a book."""
    book = db.get(Book, book_id)
    if book is None:
        raise AppError("BOOK_NOT_FOUND", f"Book {book_id} not found.", status_code=404)

    runs = list(
        db.scalars(
            select(OCRRun).where(OCRRun.book_id == book.id).order_by(OCRRun.created_at.desc())
        ).all()
    )
    state = derive_book_processing_state(db, book, runs=runs)

    start_page = book.calibration_start_page
    cal_count = book.calibration_page_count
    end_page = book.calibration_end_page or book.page_count

    if start_page is None:
        start_page, cal_count = _infer_initial_calibration_from_runs(runs)

    cal_range_end = (
        min(book.page_count, start_page + cal_count - 1)
        if (start_page is not None and cal_count is not None)
        else None
    )

    if cal_range_end is not None and cal_range_end < end_page:
        rem_start, rem_count = _first_uncovered_page_in_range(
            db, book.id, cal_range_end + 1, end_page
        )
        rem_end: int | None = end_page if rem_start is not None else None
    else:
        rem_start = None
        rem_end = None
        rem_count = 0

    # Only count genuinely untouched pages before start_page as skipped front matter
    # (never mislabel already-OCR'd or approved pages as untouched front matter).
    skipped_front_pages_count = 0
    if start_page is not None and start_page > 1:
        front_ocred = set(
            db.scalars(
                select(BookPage.page_number)
                .join(OCRBlock, OCRBlock.book_page_id == BookPage.id)
                .where(
                    BookPage.book_id == book.id,
                    BookPage.page_number < start_page,
                )
                .distinct()
            ).all()
        )
        front_approved = set(
            db.scalars(
                select(BookPage.page_number).where(
                    BookPage.book_id == book.id,
                    BookPage.page_number < start_page,
                    BookPage.review_status != "not_started",
                )
            ).all()
        )
        touched_front = front_ocred | front_approved
        skipped_front_pages_count = max(0, (start_page - 1) - len(touched_front))

    cal_pages_approved = 0
    cal_pages_ocred = 0
    if start_page is not None and cal_range_end is not None:
        cal_pages_approved = int(
            db.scalar(
                select(func.count(BookPage.id)).where(
                    BookPage.book_id == book.id,
                    BookPage.page_number >= start_page,
                    BookPage.page_number <= cal_range_end,
                    BookPage.review_status == "approved",
                )
            )
            or 0
        )
        cal_pages_ocred = int(
            db.scalar(
                select(func.count(func.distinct(OCRBlock.book_page_id)))
                .join(BookPage, OCRBlock.book_page_id == BookPage.id)
                .where(
                    BookPage.book_id == book.id,
                    BookPage.page_number >= start_page,
                    BookPage.page_number <= cal_range_end,
                )
            )
            or 0
        )

    # Book-specific active rules (isolated to this book).
    book_rules = list(
        db.scalars(
            select(CorrectionMemory).where(
                CorrectionMemory.language_code == book.language_code,
                CorrectionMemory.status == "active",
                CorrectionMemory.scope == "book_only",
                CorrectionMemory.book_id == book.id,
            )
        ).all()
    )
    targets_by_norm: dict[str, set[str]] = defaultdict(set)
    for r in book_rules:
        key = r.normalized_incorrect or normalize_lookup_form(r.incorrect_text)
        targets_by_norm[key].add(normalize_nfc(r.corrected_text).strip())
    conflicts_count = sum(1 for v in targets_by_norm.values() if len(v) > 1)

    char_patterns = extract_recurring_char_patterns(
        [
            (r.incorrect_text, r.corrected_text)
            for r in book_rules
            if r.approved_count > r.rejected_count and r.rejected_count == 0
        ]
    )

    approved_reference_pages_count = int(
        db.scalar(
            select(func.count(BookPage.id)).where(
                BookPage.book_id == book.id,
                BookPage.review_status == "approved",
            )
        )
        or 0
    )
    book_profile = build_book_language_profile(db, book) if (approved_reference_pages_count > 0 or book_rules) else None

    auto_applied_blocks_count = int(
        db.scalar(
            select(func.count(func.distinct(ReviewEdit.ocr_block_id)))
            .join(OCRBlock, ReviewEdit.ocr_block_id == OCRBlock.id)
            .join(BookPage, OCRBlock.book_page_id == BookPage.id)
            .where(
                BookPage.book_id == book.id,
                ReviewEdit.action == "auto_applied",
            )
        )
        or 0
    )

    return {
        "book_id": book.id,
        "page_count": book.page_count,
        "processing_state": state,
        "calibration_start_page": start_page,
        "calibration_page_count": cal_count,
        "calibration_range_end": cal_range_end,
        "book_end_page": end_page,
        "skipped_front_pages_count": skipped_front_pages_count,
        "remaining_start_page": rem_start,
        "remaining_end_page": rem_end,
        "remaining_pages_count": rem_count,
        "calibration_pages_ocred": cal_pages_ocred,
        "calibration_pages_approved": cal_pages_approved,
        "calibration_completed_at": book.calibration_completed_at,
        "learned_word_rules_count": len(
            [r for r in book_rules if r.approved_count > r.rejected_count and r.rejected_count == 0]
        ),
        "learned_char_patterns": char_patterns,
        "conflicting_rules_count": conflicts_count,
        "auto_applied_blocks_count": auto_applied_blocks_count,
        "approved_reference_pages_count": approved_reference_pages_count,
        "book_vocab_size": len(book_profile.book_vocab) if book_profile is not None else 0,
    }


def harvest_approved_book_corrections(
    db: Session,
    book: Book,
    *,
    page_ids: list[uuid.UUID] | None = None,
    skip_block_ids: set[uuid.UUID] | None = None,
) -> dict[str, int]:
    """Incrementally harvest human-validated word-level rules from approved pages in O(1) SQL queries.

    Guarantees:
    - Serialized per book via PostgreSQL transaction advisory lock to prevent concurrent duplicate inserts.
    - Only pages with ``review_status == 'approved'`` are treated as authoritative reference pages.
    - Uses the true latest ``ReviewEdit`` across ALL actions: reverted, ignored, or unvalidated
      ``auto_applied`` blocks are never harvested (and previously harvested rules from a reverted
      block are superseded).
    - Full-book harvests (``page_ids is None``) are strictly idempotent: repeated runs compute
      distinct source blocks per rule key and use ``max(approved_count, len(source_blocks))`` so
      ``approved_count`` never inflates on repeated calls while preserving manual UI approvals.
    - Always diffs immutable ``ocr_blocks.raw_text`` against the human-approved text and stores
      rules strictly with ``scope='book_only'`` and ``book_id=book.id`` without N+1 DB queries.
    """
    _acquire_book_harvest_lock(db, book.id)

    page_stmt = select(BookPage).where(
        BookPage.book_id == book.id,
        BookPage.review_status == "approved",
    )
    if page_ids is not None:
        if not page_ids:
            return {"created_rules": 0, "existing_rules": 0}
        page_stmt = page_stmt.where(BookPage.id.in_(page_ids))
    approved_pages = list(db.scalars(page_stmt.order_by(BookPage.page_number)).all())
    if not approved_pages:
        return {"created_rules": 0, "existing_rules": 0}

    page_num_by_id = {p.id: p.page_number for p in approved_pages}
    resolved_page_ids = list(page_num_by_id.keys())

    blocks = list(
        db.scalars(select(OCRBlock).where(OCRBlock.book_page_id.in_(resolved_page_ids))).all()
    )
    if not blocks:
        return {"created_rules": 0, "existing_rules": 0}

    block_ids = [b.id for b in blocks]
    # Fetch the TRUE latest edit across ALL actions so reverted/ignored/auto_applied are respected.
    latest_edit_by_block: dict[uuid.UUID, ReviewEdit] = {}
    for edit in db.scalars(
        select(ReviewEdit)
        .where(ReviewEdit.ocr_block_id.in_(block_ids))
        .order_by(ReviewEdit.created_at.asc(), ReviewEdit.id.asc())
    ).all():
        latest_edit_by_block[edit.ocr_block_id] = edit

    # Preload ALL active + explicitly disabled/rejected book_only rules for this book once
    # so harvesting never resurrects rules that a human explicitly disabled or rejected.
    existing_book_rules = list(
        db.scalars(
            select(CorrectionMemory).where(
                CorrectionMemory.language_code == book.language_code,
                CorrectionMemory.book_id == book.id,
                CorrectionMemory.scope == "book_only",
                CorrectionMemory.status.in_(["active", "disabled", "rejected"]),
            )
        ).all()
    )
    seen_from_block: set[tuple[uuid.UUID | None, str, str]] = {
        (
            r.source_ocr_block_id,
            r.normalized_incorrect or normalize_lookup_form(r.incorrect_text),
            normalize_nfc(r.corrected_text).strip(),
        )
        for r in existing_book_rules
    }
    existing_by_rule_key: dict[tuple[str, str, str | None, str | None], CorrectionMemory] = {}
    rules_by_source_block: dict[uuid.UUID, list[CorrectionMemory]] = defaultdict(list)
    # Sort so active rows win over tombstones if both exist, while tombstones block re-insertion.
    for r in sorted(existing_book_rules, key=lambda row: 0 if row.status == "active" else 1):
        r_key = (
            normalize_nfc(r.incorrect_text).strip(),
            normalize_nfc(r.corrected_text).strip(),
            r.left_context,
            r.right_context,
        )
        existing_by_rule_key.setdefault(r_key, r)
        if r.status == "active" and r.source_ocr_block_id is not None:
            rules_by_source_block[r.source_ocr_block_id].append(r)

    created_count = 0
    existing_count = sum(1 for r in existing_book_rules if r.status == "active")
    now = _utcnow()
    skip_ids = skip_block_ids or set()
    is_full_book_scan = page_ids is None

    # Full-book scan aggregates distinct source blocks per rule_key so repeated calls are strictly idempotent.
    full_scan_sources: dict[tuple[str, str, str | None, str | None], set[uuid.UUID]] = defaultdict(set)
    full_scan_meta: dict[tuple[str, str, str | None, str | None], tuple[str, uuid.UUID, int | None]] = {}

    for blk in blocks:
        latest = latest_edit_by_block.get(blk.id)
        # Never harvest unedited, reverted, ignored, or unvalidated auto_applied blocks.
        if latest is None or latest.action not in ("corrected", "approved"):
            if latest is not None and latest.action in ("reverted", "ignored"):
                for stale_rule in rules_by_source_block.get(blk.id, []):
                    if stale_rule.approved_count <= 1:
                        stale_rule.status = "superseded"
            continue

        raw_txt = normalize_nfc(blk.raw_text).strip()
        edited_txt = normalize_nfc(latest.edited_text).strip()
        if not raw_txt or not edited_txt or raw_txt == edited_txt:
            continue

        pairs = extract_word_level_corrections(raw_txt, edited_txt)
        current_block_pairs: set[tuple[str, str]] = set()
        for inc_raw, cor_raw, left_ctx, right_ctx in pairs:
            ok, _ = is_safe_auto_memory_rule(inc_raw, cor_raw)
            if not ok:
                continue
            inc_nfc = normalize_nfc(inc_raw).strip()
            cor_nfc = normalize_nfc(cor_raw).strip()
            norm_inc = normalize_lookup_form(inc_nfc)
            norm_left = normalize_nfc(left_ctx).strip() if left_ctx and left_ctx.strip() else None
            norm_right = normalize_nfc(right_ctx).strip() if right_ctx and right_ctx.strip() else None
            current_block_pairs.add((norm_inc, cor_nfc))
            if blk.id in skip_ids:
                continue

            rule_key = (inc_nfc, cor_nfc, norm_left, norm_right)
            if is_full_book_scan:
                full_scan_sources[rule_key].add(blk.id)
                full_scan_meta.setdefault(rule_key, (norm_inc, blk.id, page_num_by_id.get(blk.book_page_id)))
                continue

            if (blk.id, norm_inc, cor_nfc) in seen_from_block:
                continue

            existing_match = existing_by_rule_key.get(rule_key)
            if existing_match is not None:
                if existing_match.status in ("disabled", "rejected"):
                    # Respect explicit human governance: never resurrect disabled/rejected rules.
                    seen_from_block.add((blk.id, norm_inc, cor_nfc))
                    continue
                existing_match.approved_count += 1
                existing_match.status = "active"
                existing_match.normalized_incorrect = norm_inc
                existing_match.last_used_at = now
                if existing_match.source_page_number is None:
                    existing_match.source_page_number = page_num_by_id.get(blk.book_page_id)
            else:
                new_entry = CorrectionMemory(
                    language_code=book.language_code,
                    incorrect_text=inc_nfc,
                    normalized_incorrect=norm_inc,
                    corrected_text=cor_nfc,
                    left_context=norm_left,
                    right_context=norm_right,
                    unit_type=classify_unit_type(inc_nfc, cor_nfc, None),
                    scope="book_only",
                    book_id=book.id,
                    source_ocr_block_id=blk.id,
                    source_page_number=page_num_by_id.get(blk.book_page_id),
                    status="active",
                    approved_count=1,
                    rejected_count=0,
                    last_used_at=now,
                )
                db.add(new_entry)
                existing_by_rule_key[rule_key] = new_entry
            seen_from_block.add((blk.id, norm_inc, cor_nfc))
            created_count += 1

        # Supersede stale single-block rules if this block's human edit was later revised.
        for stale_rule in rules_by_source_block.get(blk.id, []):
            stale_key = (
                stale_rule.normalized_incorrect or normalize_lookup_form(stale_rule.incorrect_text),
                normalize_nfc(stale_rule.corrected_text).strip(),
            )
            if stale_key not in current_block_pairs and stale_rule.approved_count <= 1:
                stale_rule.status = "superseded"

    if is_full_book_scan and full_scan_sources:
        for rule_key, src_blocks in full_scan_sources.items():
            inc_nfc, cor_nfc, norm_left, norm_right = rule_key
            norm_inc, first_blk_id, first_page_num = full_scan_meta[rule_key]
            desired_count = len(src_blocks)
            existing_match = existing_by_rule_key.get(rule_key)
            if existing_match is not None:
                if existing_match.status in ("disabled", "rejected"):
                    # Respect explicit human governance: never resurrect disabled/rejected rules.
                    continue
                if existing_match.approved_count < desired_count:
                    created_count += desired_count - existing_match.approved_count
                    existing_match.approved_count = desired_count
                    existing_match.status = "active"
                    existing_match.normalized_incorrect = norm_inc
                    existing_match.last_used_at = now
                if existing_match.source_page_number is None and first_page_num is not None:
                    existing_match.source_page_number = first_page_num
            else:
                new_entry = CorrectionMemory(
                    language_code=book.language_code,
                    incorrect_text=inc_nfc,
                    normalized_incorrect=norm_inc,
                    corrected_text=cor_nfc,
                    left_context=norm_left,
                    right_context=norm_right,
                    unit_type=classify_unit_type(inc_nfc, cor_nfc, None),
                    scope="book_only",
                    book_id=book.id,
                    source_ocr_block_id=first_blk_id,
                    source_page_number=first_page_num,
                    status="active",
                    approved_count=desired_count,
                    rejected_count=0,
                    last_used_at=now,
                )
                db.add(new_entry)
                existing_by_rule_key[rule_key] = new_entry
                created_count += desired_count

    return {"created_rules": created_count, "existing_rules": existing_count}


def harvest_calibration_corrections(
    db: Session,
    book: Book,
) -> dict[str, int]:
    """Backward-compatible wrapper harvesting human-validated rules from all approved book pages."""
    return harvest_approved_book_corrections(db, book)


def complete_book_calibration(db: Session, book_id: uuid.UUID) -> dict[str, Any]:
    """Finalize calibration review, consolidate learned word rules, and mark calibration completed."""
    book = db.get(Book, book_id)
    if book is None:
        raise AppError("BOOK_NOT_FOUND", f"Book {book_id} not found.", status_code=404)

    harvested = harvest_calibration_corrections(db, book)
    book.calibration_completed_at = _utcnow()
    book.processing_state = "calibration_completed"
    db.commit()
    bump_sentence_context_epoch()
    db.refresh(book)

    status_payload = get_book_calibration_status(db, book.id)
    status_payload["newly_harvested_rules_count"] = harvested["created_rules"]
    log_event(
        LOGGER,
        logging.INFO,
        "Completed book OCR calibration",
        book_id=str(book.id),
        newly_harvested=harvested["created_rules"],
        learned_word_rules=status_payload["learned_word_rules_count"],
        char_patterns=len(status_payload["learned_char_patterns"]),
    )
    return status_payload


def update_book_processing_state(
    db: Session,
    book_id: uuid.UUID,
    processing_state: str,
) -> dict[str, Any]:
    """Persist an explicit book processing state (e.g., 'paused' when switching books, or resuming)."""
    if processing_state not in ALLOWED_PROCESSING_STATES:
        raise AppError(
            "INVALID_PROCESSING_STATE",
            f"Unsupported processing_state {processing_state!r}. Allowed: {sorted(ALLOWED_PROCESSING_STATES)}.",
            status_code=400,
        )
    book = db.get(Book, book_id)
    if book is None:
        raise AppError("BOOK_NOT_FOUND", f"Book {book_id} not found.", status_code=404)
    book.processing_state = processing_state
    db.commit()
    db.refresh(book)
    return get_book_calibration_status(db, book.id)


def _select_safe_candidate_for_span(
    *,
    candidates: list[CorrectionMemory],
    span_core: str,
    left_ctx: str | None,
    right_ctx: str | None,
    book_id: uuid.UUID,
    lexicon: Any | None,
    book_profile: BookLanguageProfile | None = None,
) -> tuple[CorrectionMemory, str, float, str] | None:
    """Apply strict book-isolated, context-aware safety rules before auto-applying a learned correction.

    Safety guarantees:
    1. Strictly book-isolated: ONLY active ``scope='book_only'`` rules for ``book_id`` with positive
       net evidence (``approved_count > rejected_count``) and zero rejections.
    2. Conflicting targets for the same OCR word are NEVER auto-applied unless ONE target has a
       strictly stronger actual surrounding-word context match (``ctx_rank >= 2``) or unique
       book-bigram support from approved pages.
    3. Valid known Telugu words (in the Telugu lexicon OR verified in this book's approved pages)
       are NEVER blindly overwritten globally — they require actual surrounding-word context match
       or positive book-bigram support so context-dependent words keep their meaning.
    4. Corrupted non-word OCR artifacts (absent from both lexicon and ``book_vocab``) apply
       cleanly across remaining pages whenever unambiguous.
    """
    eligible = [
        c
        for c in candidates
        if c.status == "active"
        and c.scope == "book_only"
        and c.book_id == book_id
        and c.approved_count > c.rejected_count
        and c.rejected_count == 0
    ]
    if not eligible:
        return None

    distinct_targets = {normalize_nfc(c.corrected_text).strip() for c in eligible}
    has_conflict = len(distinct_targets) > 1

    prev_tok = left_ctx.split()[-1] if left_ctx and left_ctx.split() else None
    next_tok = right_ctx.split()[0] if right_ctx and right_ctx.split() else None
    source_bigram_hits = (
        book_profile.bigram_support(prev_tok, span_core, next_tok)
        if book_profile is not None and " " not in span_core
        else 0
    )

    scored: list[tuple[tuple[int, int, int], CorrectionMemory, str, int, int]] = []
    for entry in eligible:
        ctx_label, ctx_rank = _context_score(entry, left_ctx, right_ctx, book_id)
        target_text = normalize_nfc(entry.corrected_text).strip()
        bigram_hits = (
            book_profile.bigram_support(prev_tok, target_text, next_tok)
            if book_profile is not None and " " not in target_text
            else 0
        )
        scored.append(((ctx_rank, bigram_hits, entry.approved_count), entry, ctx_label, ctx_rank, bigram_hits))
    scored.sort(key=lambda item: item[0], reverse=True)

    _best_tuple, best_entry, best_ctx_label, best_ctx_rank, best_bigram_hits = scored[0]

    # Safety Rule 2: Conflict handling — require strictly stronger actual context or unique bigram support.
    if has_conflict:
        best_target = normalize_nfc(best_entry.corrected_text).strip()
        competing = [
            (other_rank, other_bg)
            for _sc, other_entry, _ol, other_rank, other_bg in scored[1:]
            if normalize_nfc(other_entry.corrected_text).strip() != best_target
        ]
        max_other_rank = max((r for r, _ in competing), default=0)
        max_other_bg = max((bg for _, bg in competing), default=0)

        context_wins = best_ctx_rank >= 2 and best_ctx_rank > max_other_rank
        bigram_wins = best_bigram_hits > 0 and max_other_bg == 0 and source_bigram_hits == 0
        if not (context_wins or bigram_wins):
            return None

    # Safety Rule 3: Never blindly overwrite a valid Telugu word or verified book vocabulary word.
    in_lexicon = False
    if lexicon is not None and getattr(lexicon, "words", None) and " " not in span_core:
        try:
            in_lexicon = bool(lexicon.is_known_word(span_core))
        except Exception:
            in_lexicon = False
    in_book_vocab = bool(book_profile is not None and " " not in span_core and book_profile.has_word(span_core))
    is_known_valid = in_lexicon or in_book_vocab

    if is_known_valid:
        has_actual_context = best_ctx_rank >= 2 and (
            source_bigram_hits == 0 or best_ctx_rank >= 3 or best_bigram_hits > source_bigram_hits
        )
        has_unique_bigram = best_bigram_hits > 0 and source_bigram_hits == 0
        if not (has_actual_context or has_unique_bigram):
            return None

    reliability = compute_reliability_score(
        best_entry.approved_count,
        best_entry.rejected_count,
        has_conflict=has_conflict and best_ctx_rank < 2,
    )
    ctx_desc = best_ctx_label if best_ctx_rank >= 2 else ("book_bigram" if best_bigram_hits > 0 else "book_word")
    reason = f"Book calibration rule ({ctx_desc} context)"
    return best_entry, ctx_desc, reliability, reason


def apply_learned_corrections_to_page_blocks(
    *,
    db: Session,
    book: Book,
    page: BookPage,
    blocks: list[OCRBlock],
    lexicon_path: Path | None = None,
    learning_context: BookLearningContext | None = None,
    apply_book_rules: bool = True,
    use_book_vocab_context: bool = True,
    apply_char_patterns: bool = True,
) -> int:
    """Safely apply strictly book-isolated learned corrections & patterns to newly OCR'd page blocks.

    Never mutates ``ocr_blocks.raw_text`` and never writes unvalidated auto-applied text into
    ``DocumentTextBlock`` (``origin='human_approved'``). Persists append-only
    ``ReviewEdit(action='auto_applied')`` rows with structured ``applied_rules`` provenance so
    reviewers can inspect, approve, revert, or reject any auto-applied correction.
    """
    if not blocks or (not apply_book_rules and not apply_char_patterns):
        return 0

    ctx = (
        learning_context
        if learning_context is not None
        else build_book_learning_context(db, book, lexicon_path=lexicon_path)
    )
    if ctx is None or not ctx.by_incorrect:
        return 0

    by_incorrect = ctx.by_incorrect
    book_profile = ctx.book_profile if use_book_vocab_context else None
    lexicon = ctx.lexicon
    book_char_patterns = ctx.book_char_patterns if apply_char_patterns else []

    auto_applied_blocks = 0
    used_entry_ids: set[uuid.UUID] = set()

    for blk in blocks:
        original_text = normalize_nfc(blk.raw_text)
        if not original_text.strip():
            continue

        parts = _SPLIT_KEEP_WS_RE.split(original_text)
        word_slots = [idx for idx, seg in enumerate(parts) if seg and not seg.isspace()]
        if not word_slots:
            continue

        tokens = [parts[idx] for idx in word_slots]
        applied_rules: list[dict[str, Any]] = []
        consumed_word_indices: set[int] = set()

        # Pass 1: Book-specific word & phrase memory rules (longest n-gram first, up to 3 tokens).
        idx = 0 if apply_book_rules else len(tokens)
        while idx < len(tokens):
            matched_len = 0
            for length in range(min(3, len(tokens) - idx), 0, -1):
                if any((idx + k) in consumed_word_indices for k in range(length)):
                    continue
                span_tokens = tokens[idx : idx + length]
                span_raw = " ".join(span_tokens)
                span_nfc = normalize_nfc(span_raw).strip()

                lead_punct = ""
                trail_punct = ""
                lookup_key = span_nfc
                matched_exact = False
                candidates = by_incorrect.get(lookup_key)
                if candidates:
                    matched_exact = True
                    _, core_span, _ = _strip_edge_punctuation(span_nfc)
                else:
                    joiner_span = strip_telugu_joiners_for_lookup(span_nfc)
                    if joiner_span != span_nfc:
                        candidates = by_incorrect.get(joiner_span)
                        if candidates:
                            lookup_key = joiner_span
                            matched_exact = True
                            _, core_span, _ = _strip_edge_punctuation(span_nfc)
                if not candidates:
                    lead_punct, core_span, trail_punct = _strip_edge_punctuation(span_nfc)
                    if core_span and core_span != span_nfc:
                        lookup_key = core_span
                        candidates = by_incorrect.get(lookup_key)
                    if not candidates and core_span:
                        joiner_core = strip_telugu_joiners_for_lookup(core_span)
                        if joiner_core and joiner_core != core_span:
                            lookup_key = joiner_core
                            candidates = by_incorrect.get(lookup_key)

                if not candidates:
                    continue

                left_ctx = " ".join(tokens[max(0, idx - 2) : idx]) or None
                right_ctx = " ".join(tokens[idx + length : min(len(tokens), idx + length + 2)]) or None
                selected = _select_safe_candidate_for_span(
                    candidates=candidates,
                    span_core=core_span or lookup_key,
                    left_ctx=left_ctx,
                    right_ctx=right_ctx,
                    book_id=book.id,
                    lexicon=lexicon,
                    book_profile=book_profile,
                )
                if selected is None:
                    continue

                entry, ctx_label, reliability, reason = selected
                replacement_span = build_replacement_span(
                    span_nfc=span_nfc,
                    lead_punct=lead_punct,
                    trail_punct=trail_punct,
                    entry=entry,
                    matched_exact=matched_exact,
                )
                if normalize_nfc(replacement_span) == span_nfc:
                    continue

                # Apply replacement into parts preserving exact external whitespace.
                first_part = word_slots[idx]
                last_part = word_slots[idx + length - 1]
                parts[first_part] = replacement_span
                for p_idx in range(first_part + 1, last_part + 1):
                    parts[p_idx] = ""
                for k in range(length):
                    consumed_word_indices.add(idx + k)
                used_entry_ids.add(entry.id)
                applied_rules.append(
                    {
                        "correction_id": str(entry.id),
                        "original": span_nfc,
                        "replacement": replacement_span,
                        "scope": entry.scope,
                        "unit_type": entry.unit_type or "word",
                        "context_match": ctx_label,
                        "confidence": reliability,
                        "reason": reason,
                    }
                )
                matched_len = length
                break
            idx += matched_len if matched_len > 0 else 1

        # Pass 2: Recurring book-specific character confusion patterns on unknown Telugu words.
        # Protects book_vocab & lexicon words; recovers book character/place names & classical vocab first.
        if book_char_patterns:
            has_lex = lexicon is not None and bool(getattr(lexicon, "words", None))
            paren_ra_pat = next(
                (p for p in book_char_patterns if p.get("pattern_kind") == "paren_ra_vattu"),
                None,
            )
            regular_char_patterns = [
                p for p in book_char_patterns if p.get("pattern_kind") != "paren_ra_vattu"
            ]

            # Pass 2a: Book-learned Telugu '(C' -> 'C్ర' (Ra-vattu misread as '(') pattern.
            # Protects genuine balanced parenthesized clauses like '(విష్ణు చిత్తుడిలా)'.
            if paren_ra_pat is not None and "(" in original_text:
                line_midword_opens = len(_MIDWORD_PAREN_TELUGU_CONS_RE.findall(original_text))
                unmatched_word_initial_opens = max(
                    0,
                    original_text.count("(") - line_midword_opens - original_text.count(")"),
                )
                for w_idx, part_idx in enumerate(word_slots):
                    if w_idx in consumed_word_indices:
                        continue
                    tok_nfc = normalize_nfc(parts[part_idx])
                    if "(" not in tok_nfc or not _PAREN_TELUGU_CONS_RE.search(tok_nfc):
                        continue

                    has_midword = bool(_MIDWORD_PAREN_TELUGU_CONS_RE.search(tok_nfc))
                    # Strip non-paren outer punctuation while keeping '(' intact for transposition.
                    t_start = 0
                    t_end = len(tok_nfc)
                    while t_start < t_end and tok_nfc[t_start] != "(" and tok_nfc[t_start] in ".,!?;:\"'[]{}—–-।॥“”‘’/\\|•*":
                        t_start += 1
                    while t_end > t_start and tok_nfc[t_end - 1] in ".,!?;:\"'()[]{}—–-।॥“”‘’/\\|•*":
                        t_end -= 1
                    t_lead = tok_nfc[:t_start]
                    t_core = tok_nfc[t_start:t_end]
                    t_trail = tok_nfc[t_end:]

                    is_leading_paren = t_core.startswith("(") and len(t_core) >= 2 and "\u0C15" <= t_core[1] <= "\u0C39"
                    if not has_midword:
                        # Word-initial '(' must be unmatched on the line so balanced '(...)' is never altered.
                        if not is_leading_paren or unmatched_word_initial_opens <= 0:
                            continue

                    cand_word = _PAREN_TELUGU_CONS_RE.sub(lambda m: f"{m.group(1)}\u0C4D\u0C30", t_core)
                    if not cand_word or cand_word == t_core or not _TELUGU_WORD_RE.fullmatch(cand_word):
                        continue

                    book_match = book_profile.lookup_word(cand_word) if book_profile is not None else None
                    is_lex_valid = bool(has_lex and lexicon.is_known_word(cand_word))
                    if book_match is None and not is_lex_valid:
                        continue

                    resolved_word = book_match if book_match is not None else cand_word
                    parts[part_idx] = f"{t_lead}{resolved_word}{t_trail}"
                    consumed_word_indices.add(w_idx)
                    if is_leading_paren and not has_midword:
                        unmatched_word_initial_opens = max(0, unmatched_word_initial_opens - 1)
                    applied_rules.append(
                        {
                            "correction_id": None,
                            "original": t_core,
                            "replacement": resolved_word,
                            "scope": "book_only",
                            "unit_type": "char_pattern",
                            "context_match": "book_vocab_pattern" if book_match is not None else "book_pattern",
                            "confidence": 0.95 if book_match is not None else 0.92,
                            "reason": (
                                f"Book Ra-vattu pattern ((C→C్ర, seen in {paren_ra_pat['occurrences']} words)"
                            ),
                        }
                    )

            for w_idx, part_idx in enumerate(word_slots):
                if w_idx in consumed_word_indices:
                    continue
                tok = parts[part_idx]
                lead_p, core, trail_p = _strip_edge_punctuation(normalize_nfc(tok))
                if not core or len(core) < 4 or not _TELUGU_WORD_RE.fullmatch(core):
                    continue
                # Preserve classical/author words already verified on this book's approved pages.
                if book_profile is not None and book_profile.has_word(core):
                    continue
                if has_lex and lexicon.is_known_word(core):
                    continue

                vocab_candidates: list[tuple[int, str, dict[str, Any]]] = []
                lex_candidates: list[tuple[int, str, dict[str, Any]]] = []
                for pat in regular_char_patterns[:6]:
                    f_seq = pat["from_seq"]
                    t_seq = pat["to_seq"]
                    if f_seq not in core:
                        continue
                    start_pos = 0
                    while True:
                        pos = core.find(f_seq, start_pos)
                        if pos == -1:
                            break
                        cand = core[:pos] + t_seq + core[pos + len(f_seq) :]
                        if cand != core:
                            book_match = book_profile.lookup_word(cand) if book_profile is not None else None
                            if book_match is not None and book_profile is not None:
                                vocab_candidates.append((book_profile.book_vocab[book_match], book_match, pat))
                            elif has_lex and lexicon.has_exact(cand):
                                weight = int(lexicon.words.get(cand, 0))
                                if weight >= 15:
                                    lex_candidates.append((weight, cand, pat))
                        start_pos = pos + 1

                chosen_word: str | None = None
                chosen_pat: dict[str, Any] | None = None
                chosen_source = "lexicon"
                unique_vocab = {c[1] for c in vocab_candidates}
                if len(unique_vocab) == 1:
                    _, chosen_word, chosen_pat = max(vocab_candidates, key=lambda x: x[0])
                    chosen_source = "book_vocab"
                elif not unique_vocab:
                    unique_lex = {c[1] for c in lex_candidates}
                    if len(unique_lex) == 1:
                        _, chosen_word, chosen_pat = max(lex_candidates, key=lambda x: x[0])

                if chosen_word is not None and chosen_pat is not None:
                    parts[part_idx] = f"{lead_p}{chosen_word}{trail_p}"
                    applied_rules.append(
                        {
                            "correction_id": None,
                            "original": core,
                            "replacement": chosen_word,
                            "scope": "book_only",
                            "unit_type": "char_pattern",
                            "context_match": "book_vocab_pattern" if chosen_source == "book_vocab" else "book_pattern",
                            "confidence": 0.94 if chosen_source == "book_vocab" else 0.91,
                            "reason": (
                                f"Book char pattern → verified book vocabulary "
                                f"({chosen_pat['from_seq']}→{chosen_pat['to_seq']}, "
                                f"seen in {chosen_pat['occurrences']} words)"
                                if chosen_source == "book_vocab"
                                else f"Book calibration char pattern ({chosen_pat['from_seq']}→{chosen_pat['to_seq']}, "
                                f"seen in {chosen_pat['occurrences']} words)"
                            ),
                        }
                    )

        if not applied_rules:
            continue

        updated_text = "".join(parts)
        if normalize_nfc(updated_text).strip() == original_text.strip():
            continue

        # Persist strictly as append-only auto_applied ReviewEdit (never pollute human_approved DocumentTextBlock).
        db.add(
            ReviewEdit(
                ocr_block_id=blk.id,
                previous_text=blk.raw_text,
                edited_text=updated_text,
                action="auto_applied",
                reviewer_id="system:calibration",
                review_note=f"Auto-applied {len(applied_rules)} calibration correction(s)",
                applied_rules=applied_rules,
            )
        )
        auto_applied_blocks += 1

    if used_entry_ids:
        now = _utcnow()
        # Preserve updated_at so mere rule usage does not invalidate cached learning signatures.
        db.execute(
            update(CorrectionMemory)
            .where(CorrectionMemory.id.in_(list(used_entry_ids)))
            .values(last_used_at=now, updated_at=CorrectionMemory.updated_at)
        )

    return auto_applied_blocks


def reapply_calibration_rules_to_unreviewed_pages(
    *,
    db: Session,
    book_id: uuid.UUID,
    lexicon_path: Path | None = None,
) -> dict[str, Any]:
    """Safely re-apply all current learned word/pattern rules to already-OCR'd unreviewed pages in O(1) SQL.

    Strict safety guarantees:
    - Never touches pages whose ``review_status == 'approved'``.
    - Never touches any block that already has a human edit (``corrected``, ``approved``, ``ignored``, ``reverted``).
    - Never overwrites ``ocr_blocks.raw_text``; updates are append-only ``ReviewEdit(action='auto_applied')``.
    - Clears stale ``auto_applied`` text back to ``raw_text`` when previously applied rules are disabled/rejected/deleted.
    - Skips no-op re-applications when a block's latest ``auto_applied`` text already matches.
    """
    from src.services.review_service import list_book_ocr_runs

    book = db.get(Book, book_id)
    if book is None:
        raise AppError("BOOK_NOT_FOUND", f"Book {book_id} not found.", status_code=404)

    # First harvest any newly saved calibration edits so rules are up to date.
    harvest_calibration_corrections(db, book)
    db.flush()

    # Precompute the book's learning context ONCE for the entire unreviewed scan (O(1) vs O(N_pages)).
    learning_ctx = build_book_learning_context(db, book, lexicon_path=lexicon_path)

    # Scan all already-OCR'd unreviewed pages up to end_p (including pages before a later calibration batch).
    end_p = book.calibration_end_page or book.page_count

    unreviewed_pages = list(
        db.scalars(
            select(BookPage)
            .where(
                BookPage.book_id == book.id,
                BookPage.page_number >= 1,
                BookPage.page_number <= end_p,
                BookPage.review_status != "approved",
                BookPage.page_kind != "digital_text",
            )
            .order_by(BookPage.page_number)
        ).all()
    )

    pages_scanned = 0
    pages_updated = 0
    blocks_updated = 0

    if unreviewed_pages:
        runs_info = list_book_ocr_runs(db, book.id)
        usable_runs = [
            r
            for r in runs_info
            if r["status"] in ("completed", "partial") and not is_hidden_candidate_run(r.get("config"))
        ]
        if usable_runs:
            usable_ids = [r["ocr_run_id"] for r in usable_runs]
            unreviewed_page_ids = [p.id for p in unreviewed_pages]

            # Batch-count blocks per (page_id, ocr_run_id) in ONE SQL query instead of N per-page queries.
            counts_by_page_run: dict[uuid.UUID, dict[uuid.UUID, int]] = defaultdict(dict)
            for pg_id, r_id, cnt in db.execute(
                select(OCRBlock.book_page_id, OCRBlock.ocr_run_id, func.count(OCRBlock.id))
                .where(
                    OCRBlock.book_page_id.in_(unreviewed_page_ids),
                    OCRBlock.ocr_run_id.in_(usable_ids),
                )
                .group_by(OCRBlock.book_page_id, OCRBlock.ocr_run_id)
            ).all():
                counts_by_page_run[pg_id][r_id] = int(cnt)

            chosen_run_by_page: dict[uuid.UUID, uuid.UUID] = {}
            for page in unreviewed_pages:
                pg_counts = counts_by_page_run.get(page.id)
                if not pg_counts:
                    continue
                best = max(
                    usable_runs,
                    key=lambda r: (
                        pg_counts.get(r["ocr_run_id"], 0) > 0,
                        (r.get("progress_current") or 0) > 0 or r["status"] == "completed",
                        r["engine"] == "paddleocr",
                        r["status"] == "completed",
                        r.get("progress_current") or 0,
                    ),
                )
                if pg_counts.get(best["ocr_run_id"], 0) > 0:
                    chosen_run_by_page[page.id] = best["ocr_run_id"]

            if chosen_run_by_page:
                needed_run_ids = list(set(chosen_run_by_page.values()))
                target_page_ids = list(chosen_run_by_page.keys())

                # Batch-load all candidate OCRBlocks across all unreviewed pages in ONE query.
                blocks_by_page: dict[uuid.UUID, list[OCRBlock]] = defaultdict(list)
                all_block_ids: list[uuid.UUID] = []
                for blk in db.scalars(
                    select(OCRBlock)
                    .where(
                        OCRBlock.book_page_id.in_(target_page_ids),
                        OCRBlock.ocr_run_id.in_(needed_run_ids),
                    )
                    .order_by(OCRBlock.book_page_id, OCRBlock.reading_order, OCRBlock.block_index)
                ).all():
                    if chosen_run_by_page.get(blk.book_page_id) == blk.ocr_run_id:
                        blocks_by_page[blk.book_page_id].append(blk)
                        all_block_ids.append(blk.id)

                # Batch-load all ReviewEdits for those blocks in ONE query.
                edits_by_block: dict[uuid.UUID, list[ReviewEdit]] = defaultdict(list)
                if all_block_ids:
                    for ed in db.scalars(
                        select(ReviewEdit)
                        .where(ReviewEdit.ocr_block_id.in_(all_block_ids))
                        .order_by(ReviewEdit.created_at.asc(), ReviewEdit.id.asc())
                    ).all():
                        edits_by_block[ed.ocr_block_id].append(ed)

                for page in unreviewed_pages:
                    page_blocks = blocks_by_page.get(page.id)
                    if not page_blocks:
                        continue
                    pages_scanned += 1

                    # Only consider blocks that have ZERO human edits (untouched or previously auto_applied only).
                    eligible_blocks: list[OCRBlock] = []
                    prior_auto_edit_by_block: dict[uuid.UUID, ReviewEdit] = {}
                    for blk in page_blocks:
                        blk_edits = edits_by_block.get(blk.id, [])
                        has_human_action = any(
                            e.action in ("corrected", "approved", "ignored", "reverted") for e in blk_edits
                        )
                        if has_human_action:
                            continue
                        if blk_edits:
                            prior_auto_edit_by_block[blk.id] = blk_edits[-1]
                        eligible_blocks.append(blk)

                    if not eligible_blocks:
                        continue

                    eligible_ids = {b.id for b in eligible_blocks}
                    if learning_ctx is not None:
                        apply_learned_corrections_to_page_blocks(
                            db=db,
                            book=book,
                            page=page,
                            blocks=eligible_blocks,
                            lexicon_path=lexicon_path,
                            learning_context=learning_ctx,
                        )

                    new_edits = [
                        obj
                        for obj in list(db.new)
                        if isinstance(obj, ReviewEdit)
                        and obj.action == "auto_applied"
                        and obj.ocr_block_id in eligible_ids
                    ]
                    new_edit_block_ids = {ed.ocr_block_id for ed in new_edits}
                    actually_changed = 0

                    for new_ed in new_edits:
                        prev_ed = prior_auto_edit_by_block.get(new_ed.ocr_block_id)
                        if prev_ed is not None and normalize_nfc(new_ed.edited_text).strip() == normalize_nfc(
                            prev_ed.edited_text
                        ).strip():
                            db.expunge(new_ed)
                        else:
                            actually_changed += 1

                    # Clear stale auto_applied edits back to raw_text when previously applied rules were disabled/rejected/deleted.
                    for blk in eligible_blocks:
                        if blk.id in new_edit_block_ids:
                            continue
                        prev_ed = prior_auto_edit_by_block.get(blk.id)
                        if prev_ed is None:
                            continue
                        if normalize_nfc(prev_ed.edited_text).strip() != normalize_nfc(blk.raw_text).strip():
                            db.add(
                                ReviewEdit(
                                    ocr_block_id=blk.id,
                                    previous_text=prev_ed.edited_text,
                                    edited_text=blk.raw_text,
                                    action="auto_applied",
                                    reviewer_id="system:calibration",
                                    review_note="Cleared stale auto-applied rules after calibration update",
                                    applied_rules=[],
                                )
                            )
                            actually_changed += 1

                    if actually_changed > 0:
                        pages_updated += 1
                        blocks_updated += actually_changed

    db.commit()
    bump_sentence_context_epoch()

    active_rules_count = len(learning_ctx.active_entries) if learning_ctx is not None else 0

    log_event(
        LOGGER,
        logging.INFO,
        "Re-applied learned calibration rules to unreviewed pages",
        book_id=str(book.id),
        pages_scanned=pages_scanned,
        pages_updated=pages_updated,
        blocks_updated=blocks_updated,
        active_rules_count=active_rules_count,
    )
    return {
        "book_id": book.id,
        "pages_scanned": pages_scanned,
        "pages_updated": pages_updated,
        "blocks_updated": blocks_updated,
        "active_rules_count": active_rules_count,
    }


def start_book_calibration(
    *,
    db: Session,
    executor: Any,
    settings: AppSettings,
    book_id: uuid.UUID,
    start_page: int,
    calibration_page_count: int,
    end_page: int | None = None,
    engines: list[str] | None = None,
    render_dpi: int = 300,
    preprocessing_profile: str = "none",
    tesseract_psm: int = 6,
    include_digital_text_pages: bool = False,
    force_rerun: bool = False,
) -> dict[str, Any]:
    """Persist calibration settings on Book and start OCR strictly on the selected calibration range."""
    from src.services.ocr_service import create_or_reuse_ocr_runs

    book = db.get(Book, book_id)
    if book is None:
        raise AppError("BOOK_NOT_FOUND", f"Book {book_id} not found.", status_code=404)

    s_page, cal_cnt, cal_end, eff_end = validate_calibration_config(
        page_count=book.page_count,
        start_page=start_page,
        calibration_page_count=calibration_page_count,
        end_page=end_page,
    )

    book.calibration_start_page = s_page
    book.calibration_page_count = cal_cnt
    book.calibration_end_page = eff_end
    book.calibration_completed_at = None
    book.processing_state = "calibration_processing"
    db.commit()

    selected_engines = engines or ["paddle_ppocrv5_te", "tesseract_tel_best"]
    run_res = create_or_reuse_ocr_runs(
        db=db,
        executor=executor,
        settings=settings,
        book_id=book.id,
        engines=selected_engines,
        start_page=s_page,
        end_page=cal_end,
        render_dpi=render_dpi,
        preprocessing_profile=preprocessing_profile,
        tesseract_psm=tesseract_psm,
        include_digital_text_pages=include_digital_text_pages,
        force_rerun=force_rerun,
        run_phase="calibration",
        apply_calibration_corrections=False,
    )
    if run_res.get("reused_existing") and run_res.get("status") == "completed":
        book.processing_state = "calibration_review"
        db.commit()

    return {
        **run_res,
        "calibration": get_book_calibration_status(db, book.id),
    }


def start_remaining_pages_ocr(
    *,
    db: Session,
    executor: Any,
    settings: AppSettings,
    book_id: uuid.UUID,
    start_page: int | None = None,
    engines: list[str] | None = None,
    render_dpi: int = 300,
    preprocessing_profile: str = "none",
    tesseract_psm: int = 6,
    include_digital_text_pages: bool = False,
    force_rerun: bool = False,
    apply_calibration_corrections: bool = True,
) -> dict[str, Any]:
    """Complete calibration learning and start OCR on remaining pages after the calibration range."""
    from src.services.ocr_service import create_or_reuse_ocr_runs

    book = db.get(Book, book_id)
    if book is None:
        raise AppError("BOOK_NOT_FOUND", f"Book {book_id} not found.", status_code=404)

    # Always harvest any newly approved/corrected calibration edits before running remaining pages.
    harvest_calibration_corrections(db, book)
    if book.calibration_completed_at is None:
        book.calibration_completed_at = _utcnow()

    cal_start = book.calibration_start_page
    cal_count = book.calibration_page_count
    if cal_start is None:
        runs = list(
            db.scalars(
                select(OCRRun).where(OCRRun.book_id == book.id).order_by(OCRRun.created_at.desc())
            ).all()
        )
        inferred_s, inferred_c = _infer_initial_calibration_from_runs(runs)
        cal_start = inferred_s or 1
        cal_count = inferred_c or min(5, book.page_count)
    else:
        cal_count = cal_count or min(5, book.page_count)

    cal_end = min(book.page_count, cal_start + cal_count - 1)
    eff_end = book.calibration_end_page or book.page_count

    if start_page is not None:
        rem_start: int | None = max(1, min(eff_end + 1, int(start_page)))
    elif not force_rerun:
        rem_start, _ = _first_uncovered_page_in_range(db, book.id, cal_end + 1, eff_end)
    else:
        rem_start = cal_end + 1

    if rem_start is None or rem_start > eff_end:
        book.processing_state = "review_in_progress"
        db.commit()
        raise AppError(
            "NO_REMAINING_PAGES",
            f"All pages in the configured range (PDF pages {cal_start}–{eff_end}) were already processed.",
            status_code=400,
        )

    book.processing_state = "remaining_processing"
    db.commit()
    bump_sentence_context_epoch()

    selected_engines = engines or ["paddle_ppocrv5_te", "tesseract_tel_best"]
    run_res = create_or_reuse_ocr_runs(
        db=db,
        executor=executor,
        settings=settings,
        book_id=book.id,
        engines=selected_engines,
        start_page=rem_start,
        end_page=eff_end,
        render_dpi=render_dpi,
        preprocessing_profile=preprocessing_profile,
        tesseract_psm=tesseract_psm,
        include_digital_text_pages=include_digital_text_pages,
        force_rerun=force_rerun,
        run_phase="remaining",
        apply_calibration_corrections=apply_calibration_corrections,
    )
    if run_res.get("reused_existing") and run_res.get("status") == "completed":
        book.processing_state = "review_in_progress"
        db.commit()

    return {
        **run_res,
        "calibration": get_book_calibration_status(db, book.id),
    }

