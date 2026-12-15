# 20 — Book-Specific OCR Correction Learning: Source-Code Audit & Fix Plan

> **Status:** Implemented & verified  
> **Date:** 2026-12-15  
> **Scope:** End-to-end audit of book-specific OCR correction learning from UI through FastAPI, PostgreSQL, background `OCRJobExecutor`, and post-OCR correction/calibration services, plus architecture-preserving fixes and 7 automated end-to-end verification tests.

---

## Executive Summary

**Your suspicion is confirmed by the source code.** Although the application already has a substantial PostgreSQL-backed calibration and word-level correction memory system (`src/services/calibration_service.py`, `src/services/correction_service.py`, `src/services/review_service.py`, `src/services/ocr_service.py`), **multiple concrete execution-path bugs cause subsequent OCR runs on pages 6–100 to either skip learned book corrections entirely, leak corrections across books, ignore incremental approvals after page 5, blindly overwrite context-sensitive valid Telugu words, or pollute training context with unapproved machine-applied text.**

### Critical Architectural Clarification (No LLM in Current Codebase)
A full grep across `src/`, `scripts/`, and `frontend/src/` confirms:
- **There is no LLM or prompt-based correction stage anywhere in the application** (no Gemini, OpenAI, Claude, or Ollama calls).
- **Visual OCR engines** (`src/ocr/paddle_provider.py` running PaddleOCR PP-OCRv5 `PP-OCRv5_server_det+te_PP-OCRv5_mobile_rec`, and `src/ocr/tesseract_provider.py` running Tesseract 5 `tessdata_best/tel.traineddata`) are local image-to-text models that do not accept few-shot prompts at runtime.
- **Runtime learning happens in a local deterministic post-OCR stage**: `apply_learned_corrections_to_page_blocks()` (`src/services/calibration_service.py:711`) runs inside `OCRJobExecutor.execute_run()` (`src/services/ocr_service.py:734–746`) immediately after each page's visual OCR completes, creating append-only `ReviewEdit(action="auto_applied")` rows while keeping `ocr_blocks.raw_text` immutable.
- Separately, `books.training_consent` and `src/services/training_service.py` only harvest cropped PNG line images for **offline** visual model fine-tuning ZIP exports (`scripts/export_training_dataset.py`) and have **zero** runtime effect on pages 6–100.

Per Requirements 1–3, this plan **preserves the existing local-first architecture and OCR engines** (no rewrite and no unnecessary model/LLM replacement) and fixes the real defects in the harvesting, isolation, retrieval, context-disambiguation, and OCR-execution pipeline.

---

## Phase 1: Complete End-to-End Source-Code Audit

Tracing the live execution path across all 10 audit checkpoints:

| # | Audit Question | Verified Actual Behavior in Source Code | Status |
|---|---|---|---|
| **1** | **How are manually corrected pages saved?** | Single-line saves call `POST /api/v1/ocr-blocks/{block_id}/edits` → `submit_block_edit()` (`src/services/review_service.py:522`). Batch page saves/approvals call `POST /api/v1/books/{book_id}/pages/{page_number}/batch-save-approve` → `batch_save_and_approve_page()` (`src/services/review_service.py:969`). Page status updates call `PATCH /api/v1/books/{book_id}/pages/{page_number}/review-status` → `update_page_review_status()` (`src/services/review_service.py:843`). | Working (with side-effect gaps below) |
| **2** | **Are original OCR output and manually corrected text stored separately?** | **Yes.** `OCRBlock.raw_text` (`src/db/models.py`) is never mutated. Every human edit writes an append-only `ReviewEdit` row (`previous_text`, `edited_text`, `action`) and upserts `DocumentTextBlock.final_text` under `DocumentTextVersion(origin="human_approved")` (`review_service.py:570–609`). | Working (but `DocumentTextBlock` is polluted by unapproved `auto_applied` writes — see Gap G4) |
| **3** | **Are corrected pages explicitly marked as approved training/reference pages?** | **Partially / Broken.** `BookPage.review_status = "approved"` exists, and `Book` stores `calibration_start_page`, `calibration_page_count`, `calibration_end_page`, `calibration_completed_at` (`src/db/models.py:54–58`). **However, `harvest_calibration_corrections()` (`calibration_service.py:478–511`) never checks `BookPage.review_status == "approved"`!** It harvests unapproved draft edits inside the calibration window and ignores approved pages outside that window. | **Defective (G2)** |
| **4** | **Are corrections associated with the correct `book_id`?** | **Yes at write time** (`CorrectionMemory.book_id = page.book_id` at `review_service.py:655, 675, 1121` and `calibration_service.py:558`), **but undermined by default `scope="global_suggestion"`** which allows cross-book application. | **Weakened by default scope (G3)** |
| **5** | **Is correction data persisted in PostgreSQL or only in memory?** | **Persisted in PostgreSQL** (`review_edits`, `document_text_blocks`, `correction_memory`, `books.calibration_*`, `book_pages.review_status`). Only `SentenceContextModel` (`lexicon_service.py:697`) and `TeluguLexicon` (`lexicon_service.py:684`) are cached in memory (with an epoch + DB signature check). | Working (with cache/DB scope issues — G3, G4) |
| **6** | **Does the OCR pipeline retrieve approved corrections before processing subsequent pages?** | **Only on one specific path.** `OCRJobExecutor.execute_run()` (`ocr_service.py:548, 734–746`) only calls `apply_learned_corrections_to_page_blocks()` when `ocr_run.config["apply_calibration_corrections"]` is `True`. `POST /api/v1/books/{book_id}/ocr-runs` defaults `apply_calibration_corrections = False` (`schemas.py:243`, `ocr_service.py:841`), and `frontend/src/App.tsx:716–731` leaves it `undefined`/`False` for custom page ranges ("Run Selected OCR"), single-page OCR, and full-book runs. It also never harvests newly approved pages on `POST /ocr-runs`. | **Broken (G1, G7)** |
| **7** | **Are retrieved corrections actually passed to the OCR/AI model?** | **Not passed into PaddleOCR/Tesseract visual inference** (neither engine accepts runtime prompt/dictionary injection here). When `apply_calibration_corrections=True`, rules are retrieved from PostgreSQL per page and applied in the post-OCR stage `apply_learned_corrections_to_page_blocks()` (`calibration_service.py:711`), writing `ReviewEdit(action="auto_applied")`. | Post-OCR stage exists, but bypassed on standard runs (G1) |
| **8** | **Does an AI prompt instruct the model to treat corrected pages as authoritative references?** | **N/A — no LLM prompt exists.** The deterministic post-OCR engine (`calibration_service.py:617–905`) plays this role, but currently fails to treat approved pages as an authoritative book-specific vocabulary/style reference (see G5, G6). | **Missing book vocabulary/style profile (G5)** |
| **9** | **Do reference pages survive async background jobs, separate API requests, and app restarts?** | **Database state survives restarts**, and `execute_run()` opens a fresh DB session and queries `CorrectionMemory` on each page (`ocr_service.py:530, 740`). **However:** (a) separate `POST /ocr-runs` calls default `apply_calibration_corrections=False`; (b) resumed partial runs (`ocr_service.py:1001`) keep a frozen `apply_calibration_corrections=False` from before calibration; (c) idempotency reuse (`ocr_service.py:923–933`) reuses stale completed runs without applying newly learned rules. | **Partially broken (G1, G7)** |
| **10** | **Can corrections from one book accidentally influence another book?** | **YES.** Every UI edit defaults to `memory_scope = "global_suggestion"` (`ReviewEditorPanel.tsx:948, 991, 1683`, `App.tsx:1003`, `review_service.py:532, 1044`). `apply_learned_corrections_to_page_blocks()` loads `global_suggestion` rules from **other books** (`calibration_service.py:734–737`) and auto-applies them once `approved_count >= 2` (`calibration_service.py:674–677`). Furthermore, `build_sentence_context_model()` (`lexicon_service.py:763–778`) aggregates `DocumentTextBlock` rows across **all books**. | **Broken — Cross-book leakage (G3)** |

---

## Phase 2: Verification of the Actual Learning Mechanism

### Scenario Under Evaluation
> Book A (100 pages) → OCR pages 1–5 → Manually correct pages 1–5 → Mark pages 1–5 as approved reference pages → Run OCR on pages 6–100.

### Mechanism Classification
| Mechanism | Currently Implemented? | Evidence |
|---|---|---|
| Including 5 corrected pages in an LLM prompt | **No** | No LLM exists anywhere in the codebase. |
| Building a reusable book-specific correction dictionary | **Partial (defective)** | Word/phrase pairs are stored in `correction_memory` (`correction_service.py:176, 404`) and 1–2 char patterns are computed in `extract_recurring_char_patterns()` (`calibration_service.py:137`), **but** UI edits default to `global_suggestion`, harvesting ignores pages outside `[cal_start..cal_end]` and ignores `BookPage.review_status`, and no book-specific approved vocabulary/style set is built. |
| Dynamically retrieving relevant corrections per subsequent page | **Partial (defective)** | `apply_learned_corrections_to_page_blocks()` builds an in-memory lookup index (`build_suggestion_index()`) and matches 1–3 token n-grams per page with 2-word left/right context windows, **but** `_context_score()` inflates no-context same-book matches to `"medium"`, valid-word protection is bypassed whenever `approved_count >= 2`, and ZWJ/ZWNJ joiners break exact matches. |
| Passing corrections into OCR post-processing stage | **Conditional (often skipped)** | Runs inside `OCRJobExecutor.execute_run()` (`ocr_service.py:734–746`) **only** if `apply_calibration_corrections=True` in `ocr_run.config`. Skipped on standard `POST /ocr-runs`, custom range OCR, single-page OCR, and resumed runs. |

### Expected Behaviour Matrix (Pages 1–5 → Pages 6–100)
1. **Retrieve approved corrected text from pages 1–5:** **Fails when invoked via `POST /ocr-runs` or Custom Range UI** (`apply_calibration_corrections=False`); harvests unapproved pages inside `[1..5]` and ignores approved pages outside `[1..5]`.
2. **Derive useful book-specific language knowledge:** **Partial** — extracts word pairs and 1–2 char confusions, **missing** a book-specific approved vocabulary and bigram profile built from the approved pages.
3. **Identify recurring OCR mistakes, spelling conventions, author vocabulary, character/place names, literary expressions:** **Fails for names & book-specific vocabulary** — Pass 2 (`calibration_service.py:854–901`) only resolves char-pattern candidates that exist in the **global modern lexicon with `weight >= 15`** (`calibration_service.py:877–879`), so it cannot recover a character name, place name, or classical literary word learned from pages 1–5 unless it is a high-frequency dictionary word.
4. **Use learned knowledge on pages 6–100:** **Inconsistent** — works only via `POST /calibration/process-remaining` or the narrow partial-remaining preset; fails via `POST /ocr-runs`, custom ranges, single-page OCR, or resumed runs.
5. **Preserve classical Telugu / author spelling style:** **At risk** — Pass 2 does not protect words verified in the book's own approved pages (`book_vocab`), so a rare classical spelling absent from the global lexicon can be silently converted to a modern dictionary word if a char pattern matches.
6. **Apply learned corrections only when context supports them:** **Defective** — `_context_score()` (`correction_service.py:397–400`) assigns `("medium", 2)` even when neither left nor right context matches, and `_select_safe_candidate_for_span()` (`calibration_service.py:689–695`) allows `approved_count >= 2` to override valid-word protection with **zero** context match.
7. **Never blindly replace context-dependent words:** **Fails** — if a valid Telugu word (e.g., `కల` vs `కళ`, `వరం` vs `వారం`, `పదం` vs `పాదం`) is corrected twice on pages 1–5, `strong_book_evidence` (`approved_count >= 2`) blindly replaces **every** occurrence on pages 6–100 regardless of sentence context.

---

## Phase 3: Concrete Implementation Gaps (With Source-Code Evidence)

### G1 (Critical): `apply_calibration_corrections` Defaults to `False` on Standard OCR Paths
- **Where:** `src/api/schemas.py:243`, `src/services/ocr_service.py:548, 734, 841`, `frontend/src/App.tsx:716–731`, `frontend/src/components/OcrRunnerDrawer.tsx:579`.
- **What happens:** Submitting pages 6–100 via `POST /api/v1/books/{book_id}/ocr-runs`, the drawer's **Custom Run Configuration ("Run Selected OCR")**, single-page OCR (`App.tsx:1739`), or **Full Book** passes `apply_calibration_corrections=False`. `execute_run()` completely skips `apply_learned_corrections_to_page_blocks()`. Furthermore, `create_or_reuse_ocr_runs()` never triggers harvesting of recently approved pages.

### G2 (Critical): Harvesting Is Hardcoded to a Single Initial Range and Ignores Page Approval Status
- **Where:** `src/services/calibration_service.py:465–566` (`harvest_calibration_corrections`).
- **What happens:**
  1. Queries only `BookPage.page_number` in `[calibration_start_page, cal_end]` (defaulting to `1..5`). **Approved edits on pages 6, 7, … are never harvested** (breaking incremental learning, Test 6).
  2. Never filters by `BookPage.review_status == "approved"`. Unapproved draft pages inside `[1..5]` are harvested as if authoritative (breaking approval gating, Test 7).
  3. Filters `ReviewEdit.action.in_(["corrected", "approved"])` *before* selecting the latest edit (`calibration_service.py:507`). If a reviewer edited a block and later **reverted** (`action="reverted"`) or **ignored** (`action="ignored"`) it, the reverted edit is resurrected and turned into a permanent correction rule!

### G3 (Critical): Cross-Book Contamination by Default (`scope="global_suggestion"`)
- **Where:** `frontend/src/components/ReviewEditorPanel.tsx:948, 991, 1683`, `frontend/src/App.tsx:1003`, `src/services/review_service.py:532, 1044`, `src/services/calibration_service.py:514–564, 674–677, 734–737`, `src/services/lexicon_service.py:763–778`.
- **What happens:**
  1. Manual edits default to `memory_scope="global_suggestion"`, not `"book_only"`.
  2. When Book B corrects a word twice with default settings, `approved_count >= 2` allows Book B's `global_suggestion` rule to **auto-apply inside Book A** (`calibration_service.py:674–677`).
  3. Because `harvest_calibration_corrections()` checks `seen_from_block` across *all* rules for `book_id` (including `global_suggestion` rules), it skips creating a `book_only` rule when the user already saved with the default `global_suggestion` scope — leaving Book A's rules exposed globally and without `book_only` precedence (`calibration_service.py:646`).
  4. `build_sentence_context_model()` (`lexicon_service.py:763–778`) pulls up to 15,000 `DocumentTextBlock` rows across **all books**.

### G4 (Critical): Unapproved `auto_applied` Text Pollutes `DocumentTextBlock` and Training Context
- **Where:** `src/services/calibration_service.py:924–943`, `src/services/lexicon_service.py:763–778`, `src/services/review_service.py:1060–1191`, `src/services/export_service.py:308–314`.
- **What happens:**
  1. `apply_learned_corrections_to_page_blocks()` writes unreviewed machine-generated `auto_applied` text directly into `DocumentTextBlock` inside `DocumentTextVersion(origin="human_approved")`.
  2. `build_sentence_context_model()` harvests all `DocumentTextBlock` rows without checking page approval or human validation — treating unapproved machine outputs as verified vocabulary and bigrams (violating Requirement 10 & Test 7).
  3. When dual engines (`paddleocr` + `tesseract`) both run on remaining pages, both write `DocumentTextBlock` rows for the same page into `DocumentTextVersion`, duplicating unreviewed text.
  4. `batch_save_and_approve_page()` (`review_service.py:1172–1191`) approves untouched `auto_applied` blocks without incrementing `approved_count` on triggering rules, and edits against `auto_applied` blocks neither record `rejected_count` on overridden rules nor diff against immutable `blk.raw_text` (`review_service.py:1061, 1107`).

### G5 (High): No Book-Specific Approved Vocabulary or Style Protection
- **Where:** `src/services/calibration_service.py:757–764, 853–902`.
- **What happens:**
  1. Pass 2 (char-pattern recovery) checks `lexicon.is_known_word(core)` only against the global modern lexicon — it has no `book_vocab` extracted from the book's approved pages. Classical Telugu spellings (`గ్రాంథిక`), archaic inflections, or proper nouns verified on pages 1–5 are unprotected.
  2. Pass 2 only accepts replacements where `lexicon.has_exact(cand)` and `weight >= 15` (`calibration_service.py:877–879`). Recurring 1–2 char OCR corruptions of **character names, place names, or rare literary terms** present in pages 1–5 cannot be recovered on pages 6–100.

### G6 (High): Context-Aware Disambiguation Flaws & Blind Valid-Word Replacement
- **Where:** `src/services/correction_service.py:348–401` (`_context_score`), `src/services/calibration_service.py:617–708` (`_select_safe_candidate_for_span`).
- **What happens:**
  1. `_context_score()` gives `("medium", 2)` to a same-book rule with **zero** matching context words — tied with a rule that genuinely matches a left or right neighbor (`correction_service.py:395–400`).
  2. `_select_safe_candidate_for_span()` lines `687–696` let `strong_book_evidence` (`approved_count >= 2`) bypass context checks on **known valid Telugu words**. A real-word OCR mistake corrected twice on pages 1–5 will blindly overwrite valid uses of that word across pages 6–100 even when the surrounding context contradicts it (fails Test 5).
  3. Line-boundary rules with only 1 side of context (`e_left_tokens` or `e_right_tokens` empty) are promoted to `("strong", 3)` on a single matching token (`correction_service.py:391–394`), which can fire on common particles like `అని`, `లో`, `మరియు`.

### G7 (High): Resumed Runs, Separate API Calls, and Idempotency Reuse Ignore New Learning
- **Where:** `src/services/ocr_service.py:217–241, 548, 923–945, 1001–1022`.
- **What happens:**
  1. Resuming a `partial` run created before calibration keeps `cfg["apply_calibration_corrections"] = False`.
  2. `create_or_reuse_ocr_runs()` with `force_rerun=False` returns an earlier completed run even if new approved reference pages were added since, without notifying or re-evaluating unreviewed blocks.
  3. `execute_run()` never checks whether new approved pages exist to harvest before processing pending pages.

### G8 (Medium-High): Telugu Unicode Joiner (ZWJ/ZWNJ) & Asymmetric Punctuation Lookup Mismatches
- **Where:** `src/services/correction_service.py:50–56`, `src/services/calibration_service.py:795–827`.
- **What happens:**
  1. `normalize_lookup_form()` applies NFC and trims punctuation, but does **not** index a joiner-normalized (`\u200c`/`\u200d`-stripped) lookup fallback. If PaddleOCR emits `న్‍` or stray ZWNJ on page 6 when page 2 had `న్` (or vice versa), exact key lookup misses.
  2. When a rule preserves asymmetrical OCR punctuation (e.g., `(పగమబాగం → ప్రథమభాగం`), matching via `core_span` and prepending `lead_punct` at `calibration_service.py:824` can re-attach the broken punctuation (`(ప్రథమభాగం`).

### G9 (Medium): Chained Human Edits Record Intermediate Typos Instead of `raw_text → final_text`
- **Where:** `src/services/review_service.py:568, 644–680, 1061, 1106–1125`.
- **What happens:** If a reviewer fixes raw OCR `A` to `B`, notices a typo, and fixes `B` to `C`, `submit_block_edit()` diffs `previous_text` (`B`) → `edited_text` (`C`) instead of diffing `raw_text` (`A`) → `C`, creating a useless rule `B → C` and leaving the stale rule `A → B` active.

### G10 (Medium): `reapply_calibration_rules_to_unreviewed_pages()` Leaves Stale Side Effects on No-Op Expunge
- **Where:** `src/services/calibration_service.py:1048–1067`.
- **What happens:** When skipping an unchanged re-application, `db.expunge(new_ed)` removes the `ReviewEdit` while leaving `DocumentTextBlock` and `entry.last_used_at` already mutated (resolved cleanly once G4 stops `apply_learned_corrections_to_page_blocks()` from mutating `DocumentTextBlock`).

---

## Phase 4: Architecture-Preserving Fix Plan

All changes preserve the existing FastAPI + PostgreSQL + React/Vite + PaddleOCR/Tesseract architecture. **No database schema migration is required** (existing `book_pages.review_status`, `books.calibration_*`, `correction_memory`, `review_edits`, and `document_text_blocks` already hold all required columns).

### Step 1 — Book-Specific Learning Profile & Strict Approved-Page Harvesting (`src/services/calibration_service.py`)
1. **Build `BookLanguageProfile` (in-memory per-page / per-run structure loaded fresh from PostgreSQL):**
   - Query **all approved pages** of the current book: `BookPage.book_id == book.id` AND `BookPage.review_status == "approved"`.
   - From each approved page's **human-validated** blocks (latest `ReviewEdit` across *all* actions must NOT be `reverted`, `ignored`, or unvalidated `auto_applied`; fallback to `DocumentTextBlock` / `raw_text` for approved blocks that needed no text change), extract:
     - `approved_page_numbers: set[int]`
     - `book_vocab: Counter[str]` — verified Telugu words appearing in approved pages (author vocabulary, classical spellings, character names, place names, literary expressions).
     - `book_left_bigrams: Counter[tuple[str, str]]` & `book_right_bigrams: Counter[tuple[str, str]]` — verified adjacent Telugu word pairs in this book.
     - `book_skeleton_vocab: dict[str, set[str]]` — visual-skeleton index over `book_vocab` so recurring char-pattern errors on character/place names can be matched directly against this book's verified vocabulary.
2. **Fix `harvest_calibration_corrections(db, book)` (add `harvest_approved_book_corrections` and keep `harvest_calibration_corrections` as a delegating alias):**
   - Scan **ALL `BookPage` rows where `book_id == book.id` and `review_status == "approved"`** (supports initial 5 pages at *any* start offset AND incremental pages 6, 7, …, N).
   - Fetch the **true latest** `ReviewEdit` per `OCRBlock` across **all actions** (do not pre-filter by `action in ['corrected', 'approved']` before picking latest). Skip any block whose latest action is `reverted`, `ignored`, or `auto_applied` (so reverted edits and unvalidated machine outputs never become rules).
   - Diff **immutable `blk.raw_text`** against `latest_edit.edited_text` using `extract_word_level_corrections()`.
   - Record every harvested rule with **`scope="book_only"`** and `book_id=book.id`.
   - Deduplicate `seen_from_block` strictly against `scope="book_only"` rules for `book.id` (never suppressed by a `global_suggestion` row).
   - Also supersede/deactivate stale rules from the same `source_ocr_block_id` if the human later changed that block's correction from `A → B` to `A → C`.
3. **Wire incremental harvesting cleanly:**
   - Call `harvest_approved_book_corrections(db, book)` automatically when:
     - A page is marked `review_status == "approved"` in `update_page_review_status()` (`review_service.py:843`) or `batch_save_and_approve_page()` (`review_service.py:969`).
     - `complete_book_calibration()`, `start_remaining_pages_ocr()`, `reapply_calibration_rules_to_unreviewed_pages()`, or `create_or_reuse_ocr_runs()` (when learning is active) executes.
     - Inside `OCRJobExecutor.execute_run()` right before processing pending pages (and refresh from PostgreSQL per page so mid-job incremental approvals on other pages take effect immediately).

### Step 2 — Strict Book Isolation by Default (`review_service.py`, `calibration_service.py`, `lexicon_service.py`, Frontend)
1. **Default `memory_scope` to `"book_only"`** in:
   - `src/services/review_service.py` (`submit_block_edit` line 532, `batch_save_and_approve_page` line 1044)
   - `frontend/src/App.tsx` (line 1003)
   - `frontend/src/components/ReviewEditorPanel.tsx` (lines 948, 991, 1683)
   - Keep `"global_suggestion"` selectable explicitly by the user for manual review suggestions.
2. **Isolate automatic post-OCR application strictly to the current book (`calibration_service.py:728–740`):**
   - `apply_learned_corrections_to_page_blocks()` loads **ONLY** `CorrectionMemory` rows where `CorrectionMemory.book_id == book.id`, `CorrectionMemory.scope == "book_only"`, `status == "active"`, and `approved_count > rejected_count` (with `rejected_count == 0`).
   - Book B's rules — even `global_suggestion` rules — will **never** auto-apply to Book A during OCR processing.
3. **Isolate `build_sentence_context_model()` (`src/services/lexicon_service.py:740–817`):**
   - Populate `book_words` and `book`-weighted bigrams **only** from `DocumentTextBlock` rows belonging to **`book_id` on `BookPage.review_status == "approved"`** (and human-validated blocks, never unapproved `auto_applied` text).
   - Keep `extra_skeleton_index` for `book_id` strictly scoped to `book_id` (plus explicit `CustomDictionaryWord`), preventing Book B's proper nouns or typos from polluting Book A's autocorrect proposals.

### Step 3 — Always Retrieve & Apply Learned Book Knowledge on Subsequent OCR Runs, Resumes & Restarts (`src/services/ocr_service.py`, `src/api/schemas.py`, `frontend/src/App.tsx`)
1. **Auto-enable learning on subsequent OCR runs:**
   - Change `OCRRunCreateRequest.apply_calibration_corrections` (`src/api/schemas.py:243`) from `bool = False` to `bool | None = None` (`None` = auto).
   - In `create_or_reuse_ocr_runs()` (`src/services/ocr_service.py:841`):
     - When `apply_calibration_corrections is None`: resolve to `True` automatically whenever `run_phase != "calibration"` AND the book has at least one `approved` page or active `book_only` rule (after running `harvest_approved_book_corrections(db, book)`).
     - When explicitly `False` (e.g., `start_book_calibration()`), keep it `False`.
   - In `OCRJobExecutor.execute_run()` (`src/services/ocr_service.py:548, 734`):
     - Re-evaluate effective learning flag at runtime for non-calibration runs: if `cfg.get("apply_calibration_corrections")` is `True` OR (`run_phase != "calibration"` and `cfg.get("apply_calibration_corrections") is None` and the book has approved pages/rules), harvest any newly approved pages and run `apply_learned_corrections_to_page_blocks()` on every processed page.
     - On `resume_ocr_run()` (`ocr_service.py:1001`): if `run_phase != "calibration"` and the book now has approved pages / learned book rules while `cfg["apply_calibration_corrections"]` was previously `False` (non-explicit legacy default), enable it on resume so remaining pages benefit after mid-book calibration or server restart.
2. **Frontend wiring (`frontend/src/App.tsx:716–731`):**
   - Pass `applyCalibrationCorrections: undefined` (auto) on `handleStartOcr()` for custom ranges, remaining pages, single-page OCR, and partial drafts so the backend automatically uses the book's approved pages/rules on every subsequent OCR request without requiring the user to remember a specific button.

### Step 4 — Context-Aware Disambiguation, Classical Style Preservation & Book-Vocab Recovery (`src/services/correction_service.py`, `src/services/calibration_service.py`)
1. **Fix `_context_score()` (`src/services/correction_service.py:348–401`):**
   - Return distinct, non-overlapping ranks:
     - `("strong", 4)`: both `left_match` and `right_match` match (substantive neighbors).
     - `("strong", 3)`: exact multi-token single-side match when the opposite rule side is empty, OR single-side substantive (non-stopword/non-punct, length >= 2) match when opposite rule side is empty.
     - `("medium", 2)`: **actual** single-side neighbor match (`left_match or right_match`) when both sides were recorded on the rule.
     - `("none", 1)`: same-book rule with **no** surrounding neighbor match (distinct from `"medium"`!).
     - `("weak", 0)`: cross-book rule with no neighbor match.
   - This guarantees an actual context match (`rank >= 2`) always strictly outranks a context-free match (`rank == 1`).
2. **Fix `_select_safe_candidate_for_span()` (`src/services/calibration_service.py:617–708`):**
   - Accept `book_profile: BookLanguageProfile` alongside `lexicon`.
   - **Conflict guard:** When multiple distinct targets exist for the same OCR span (`has_conflict`), auto-apply **only** when the winning candidate has an actual surrounding-word context match (`best_ctx_rank >= 2`, i.e., `"medium"` or `"strong"`) AND strictly outranks every competing target (`best_ctx_rank > other_rank`), OR is uniquely supported by a `book_left_bigrams` / `book_right_bigrams` match on the current page's neighbors. Otherwise skip auto-apply and surface suggestions for human review.
   - **Valid-word & classical-style protection (CRITICAL for Test 5 & Expected Behaviour #5–#7):**
     - Check whether `span_core` is a **valid Telugu word** (`lexicon.is_known_word(span_core)` OR `span_core in book_profile.book_vocab`).
     - If `span_core` IS a valid word (or verified word in this book's approved pages), **NEVER blindly replace it without context!** Require **either**:
       - An actual surrounding-word context match (`best_ctx_rank >= 2`, i.e., left and/or right neighbor matches the rule's recorded context, and stronger than any competing meaning), **OR**
       - A direct `book_left_bigrams` / `book_right_bigrams` match for `(prev_word, corrected_target)` or `(corrected_target, next_word)` while `(prev_word, span_core)` and `(span_core, next_word)` are absent from `book_profile`.
     - Remove the old `strong_book_evidence` (`approved_count >= 2`) bypass that blindly overwrote valid words without context!
     - If `span_core` is an **invalid OCR artifact** (not in `lexicon` and not in `book_profile.book_vocab`), allow an unambiguous, zero-rejection book rule (`approved_count >= 1`, `rejected_count == 0`) to apply reliably across pages 6–100 even in unseen sentences.
3. **Enhance Pass 2 (recurring book char-pattern recovery, `calibration_service.py:853–902`):**
   - **Protect `book_vocab` first:** Skip any token where `core in book_profile.book_vocab` (preserves classical spellings, character names, and author style verified on pages 1–5).
   - **Recover book-specific names & vocabulary first:** When applying a learned book char pattern (`from_seq → to_seq`, confirmed in `>= 2` distinct calibrated words) to an unknown OCR token, check `book_profile.book_vocab` FIRST! If exactly one candidate matches a verified word/name from this book's approved pages, recover it cleanly (with `reason: "Book char pattern → verified book vocabulary"`).
   - Fall back to `lexicon.has_exact(cand)` (`weight >= 15`) only when no `book_vocab` candidate matched and the replacement does not conflict with `book_vocab`.

### Step 5 — Keep Unapproved Machine Suggestions Out of Human-Approved State (`calibration_service.py`, `review_service.py`, `export_service.py`)
1. **In `apply_learned_corrections_to_page_blocks()` (`calibration_service.py:910–944`):**
   - Persist auto-applied outputs **only** as append-only `ReviewEdit(action="auto_applied", reviewer_id="system:calibration", applied_rules=...)`.
   - **Stop writing unapproved `auto_applied` text into `DocumentTextBlock`** (`DocumentTextVersion(origin="human_approved")`). `DocumentTextBlock` is populated only when a human edits/approves a block (`submit_block_edit`, `batch_save_and_approve_page`, or `update_page_review_status(..., "approved")`).
2. **In `review_service.py`:**
   - In `submit_block_edit()` and `batch_save_and_approve_page()`:
     - When a human edits a block whose `latest_edit.action == "auto_applied"` and changes its text, increment `rejected_count` on any overridden rule IDs and extract new word corrections by diffing **`blk.raw_text` → `edited_text`** (not `auto_applied_text` → `edited_text`).
     - When a human approves an untouched `auto_applied` block during `batch_save_and_approve_page()`, increment `approved_count` on the triggering rule IDs (matching `submit_block_edit()` line 639–641).
     - When a human corrects a block twice in a row, diff `blk.raw_text` → `edited_text` for memory capture so intermediate human typos are never stored as rules.
3. **In `export_service.py:305–315`:**
   - Prefer runs with human-verified `DocumentTextBlock` or human `ReviewEdit` actions (`corrected`, `approved`, `ignored`) over runs that only have `auto_applied` edits when selecting the best run per page, while still exporting `auto_applied` draft text via `latest_edit_by_block` for unreviewed pages.

### Step 6 — Telugu Unicode Joiner Normalization & Edge-Punctuation Safety (`correction_service.py`, `calibration_service.py`)
1. Add a joiner-stripped lookup key (`strip_telugu_joiners(norm_key)`) as a secondary index key in `build_suggestion_index()` while keeping `entry.corrected_text` strictly untouched NFC (preserving classical nakara-pollu `న్‍` / `న్‌`).
2. Fix `calibration_service.py:824` so that when a rule's `incorrect_text` itself carries asymmetrical leading/trailing punctuation (e.g., `(పగమబాగం → ప్రథమభాగం`), matching on the full `span_nfc` does not re-prepend `lead_punct` / re-append `trail_punct`.

### Step 7 — Visibility & Documentation Updates
- Expose `approved_reference_pages_count` and `book_vocab_size` cleanly in `BookCalibrationStatusResponse` (additive optional fields with defaults so existing clients stay compatible).
- Update `docs/19-ocr-calibration-and-word-learning.md`, `docs/08-correction-memory-and-learning.md`, and `docs/issues-and-fixes.md` after implementation & verification.

---

## Phase 5: Automated End-to-End Test Plan

Create a dedicated PostgreSQL-backed integration test suite `tests/test_book_ocr_learning_e2e.py` using a deterministic mock/stub OCR provider (so exact Telugu OCR mistakes, repeated words, proper nouns, classical spellings, and homographs are controlled deterministically while running through the **real** FastAPI endpoints, `OCRJobExecutor` background threads, PostgreSQL database, Alembic migrations, and `apply_learned_corrections_to_page_blocks()`):

1. **Test 1 — Basic Learning (5 Approved Reference Pages → Page 6 via Separate OCR Request):**
   - Upload a 6-page book.
   - Run OCR on pages 1–5 via standard `POST /api/v1/books/{id}/ocr-runs`.
   - Manually correct recurring OCR mistakes across pages 1–5 and mark pages 1–5 `approved` (`PATCH .../review-status` / `POST .../batch-save-approve`).
   - Process page 6 in a **separate** standard `POST /api/v1/books/{id}/ocr-runs` request (without manually setting `apply_calibration_corrections` or calling `/calibration/process-remaining`).
   - Assert: page 6's `OCRBlock.raw_text` remains untouched; `ReviewEdit(action="auto_applied")` exists with structured `applied_rules` provenance; `GET /books/{id}/pages/6/review` returns the corrected text; `DocumentTextBlock` is NOT prematurely polluted before human approval.
2. **Test 2 — Repeated OCR Mistakes & Book-Specific Character/Place Name Recovery:**
   - Introduce the same OCR mistake across multiple pages (plus a recurring 1-char OCR confusion affecting a book-specific character/place name verified on pages 1–5 that is NOT in the global dictionary).
   - Correct and approve pages 1–5.
   - Process pages 6–8 and verify both repeated word mistakes and the book-specific character/place name are recovered faithfully, while classical Telugu spelling verified on pages 1–5 is preserved untouched.
3. **Test 3 — Strict Book Isolation (Book A vs. Book B):**
   - Create Book A and Book B.
   - In Book B, correct word `X` → `Y_B` across multiple approved pages (even with `approved_count >= 2`).
   - In Book A, correct word `X` → `Y_A` (or leave `X` uncorrected in Book A).
   - Process subsequent pages of Book A and verify Book A **never** applies `Y_B`, and uses only Book A's own learned corrections.
4. **Test 4 — Application Restart Persistence:**
   - Upload Book A, OCR & approve pages 1–5.
   - Tear down the FastAPI app + SQLAlchemy engine + `OCRJobExecutor` completely and construct a brand-new `create_app(settings)` + `TestClient` instance against the same PostgreSQL DB.
   - Process page 6 in the restarted instance and verify pages 1–5's learned rules and vocabulary are still retrieved from PostgreSQL and applied to page 6.
5. **Test 5 — Context-Aware Correction (No Blind Global Replacement of Valid Words):**
   - Use a real Telugu word that is valid in one context and a mistake in another (e.g., `కల` valid in `"రాత్రి మంచి కల వచ్చింది"`, versus OCR mistake for `కళ` in `"నాట్య కల గొప్పది"` — plus conflicting rules `X → Y1` in Context 1 and `X → Y2` in Context 2).
   - Correct `కల → కళ` twice in the `"నాట్య ... గొప్పది"` context on approved pages 1–5 (`approved_count == 2`).
   - Process page 6 containing **both** `"నాట్య కల గొప్పది"` AND `"రాత్రి మంచి కల వచ్చింది"`.
   - Verify `"నాట్య కల గొప్పది"` IS corrected to `"నాట్య కళ గొప్పది"`, while `"రాత్రి మంచి కల వచ్చింది"` is **NOT** blindly replaced!
6. **Test 6 — Incremental Learning (Pages 1–5 → Page 6 → Approve Page 6 → Page 7):**
   - Approve pages 1–5, process page 6.
   - Manually correct a **brand-new** recurring OCR mistake on page 6 and mark page 6 `approved`.
   - Process page 7 via a separate API request and verify page 7 automatically picks up and applies the new rule learned from page 6.
7. **Test 7 — Negative Test (Unapproved Auto-Applied & Unapproved/Reverted Drafts Never Become Authoritative Training Data):**
   - Create an unapproved draft edit on page 1 (`review_status="in_review"`), a reverted edit on page 2 (`action="reverted"`), and an unapproved `auto_applied` block on page 6.
   - Process page 7 and verify:
     - Unapproved draft edits on page 1 are NOT harvested into book rules.
     - Reverted edits on page 2 are NOT resurrected into book rules.
     - Unapproved `auto_applied` text on page 6 is NOT written to `DocumentTextBlock`, does NOT enter `book_vocab`, and does NOT generate or reinforce authoritative training rules until a human explicitly validates it.

---

## Phase 6: Verification & Acceptance Checklist (After Implementation)

1. Run full backend test suite including the new end-to-end suite:
   ```sh
   .venv/bin/pytest tests/test_book_ocr_learning_e2e.py tests/test_calibration_and_word_memory.py tests/test_phase4_correction_memory.py tests/test_lexicon_and_autocorrect.py -v
   .venv/bin/pytest -v
   ```
2. Run frontend unit tests and production build:
   ```sh
   cd frontend && npm test && npm run build
   ```
3. Produce the final verification report covering:
   - Exact findings & root causes
   - Files and functions modified
   - Schema changes (none required)
   - Prompt/post-OCR pipeline changes
   - Exact runtime retrieval & application flow
   - Full test results and any remaining limitations (e.g., visual OCR model weights themselves still require offline fine-tuning via `training_service.py` for severe font/glyph degradation that doesn't yield recoverable tokens).
