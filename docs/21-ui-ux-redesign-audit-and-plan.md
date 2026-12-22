# Phase 1 Codebase Audit, Feature Inventory & UI/UX Redesign Implementation Plan

> **Date:** 2026-12-22  
> **Scope:** Complete codebase audit (Phase 1) and phased architectural plan (Phases 2–7) for transforming **Telugu Digitizer** (`https://lahari.org/telugu/`) into a clean, intuitive Telugu Book Digitization & Proofreading Studio.  
> **Code modified in Phase 1:** None (audit and plan only).

---

## 1. Existing Architecture Overview

### Frontend (`frontend/src/`)
- **Stack:** React 19 + TypeScript + Vite 6 + Vitest/Testing Library + `pdfjs-dist` (dynamically imported). Zero third-party UI component libraries; single `@layer`-structured stylesheet ([app.css](file:///Users/shanmukhan/Developer/repo/telugu-digitizer/frontend/src/styles/app.css), 3,412 lines).
- **Routing & State:** Single-page shell in [App.tsx](file:///Users/shanmukhan/Developer/repo/telugu-digitizer/frontend/src/App.tsx) (1,876 lines) using React `useState`/`useRef` and URL query params (`?view=review|dictionary|memory|export&book=<uuid>&page=<n>&q=<term>`). No client router library.
- **Current Views (`WorkspaceView`):** `review` (Proofread), `dictionary` (Dictionary), `memory` (Memory), `export` (Export).
- **Current Modals / Drawers / Overlays:**
  - `ImportBookDialog` (single-step PDF upload form via `BookUploadForm`)
  - `SwitchBookDialog` (pause/switch book confirmation)
  - `OcrRunnerDrawer` (slide-over `<dialog>` hosting active/resumable runs, continuation banner, `CalibrationSetupPanel`, presets, custom engine/DPI/preprocessing config, completed runs)
  - `QuickLookupDialog` (modal dictionary lookup via `Ctrl/⌘+D`)
  - `ShortcutsDialog` (8 shortcuts + 4 studio guarantees via `?`)
  - `TeluguKeyboard` (docked InScript + Phonetic keyboard)
  - `ToastRegion` (transient notifications)
  - **Orphaned component:** `DeleteConfirmDialog.tsx` exists and is tested, and `deleteBook()` exists in `client.ts`, but it is **never mounted** in `App.tsx`.

### Backend (`src/`) & Database (`alembic/`, PostgreSQL 17)
- **API:** FastAPI (`src/api/app.py`, `src/api/routes.py`, `src/api/schemas.py`), 35+ REST endpoints under `/api/v1/`, GZip middleware, CSRF/origin checks, sliding-window rate limiter, optional Basic Auth & admin-gated `DELETE` routes.
- **Database Schema (through `0006_performance_indexes`):**
  - `books` (`title`, `author`, `publisher`, `publication_year`, `language_code`, `orthography_profile`, `source_storage_key`, `source_sha256`, `page_count`, `rights_status`, `training_consent`, `processing_state`, `calibration_start_page`, `calibration_page_count`, `calibration_end_page`, `calibration_completed_at`). **Missing columns requested for New Book wizard:** `subject` (category) and `description`.
  - `book_pages` (`page_number`, `page_kind` = `scanned_image|digital_text|mixed`, `image_storage_key`, `image_sha256`, `width_px`, `height_px`, `render_dpi`, `digital_text_content`, `review_status` = `not_started|in_review|approved|needs_attention`).
  - `ocr_runs` & `processing_jobs` & `model_registry` (durable, resumable, idempotent runs; `config` JSONB stores engine, page range, DPI, preprocessing, `run_phase`, `apply_calibration_corrections`).
  - `ocr_blocks` (immutable `raw_text`, `normalized_text`, `confidence`, `polygon`, `reading_order`, `raw_engine_payload` JSONB).
  - `review_edits` (append-only `previous_text`, `edited_text`, `action` = `corrected|approved|reverted|ignored|auto_applied`, `applied_rules` JSONB, `review_note`, `created_at`).
  - `document_text_versions` & `document_text_blocks` (current `human_approved` transcript blocks with `final_text`, `block_role` = `paragraph|heading_1|heading_2|verse|ignore`).
  - `correction_memory` (word/phrase/char-pattern rules with `scope` = `book_only|global_suggestion`, `book_id`, `source_ocr_block_id`, `source_page_number`, `left_context`, `right_context`, `status`, `approved_count`, `rejected_count`).
  - `training_samples` (opt-in verified line image crops + ground-truth text when `book.training_consent=True`).
  - `custom_dictionary_words` (global user-added Telugu dictionary words — **not** book-scoped).
  - `exports` (validated DOCX/TXT artifacts + manifest JSON).

---

## 2. Complete Feature Inventory

| Feature | Existing Implementation | Purpose | Dependencies | Keep / Improve |
|---|---|---|---|---|
| **OCR Execution & Dual-Lane Engine Pipeline** | `src/services/ocr_service.py`, `paddle_worker.py`, `tesseract_provider.py`; `OcrRunnerDrawer.tsx`, `OcrStatusBar.tsx` | Run pinned PaddleOCR PP-OCRv5 (`te`) and/or Tesseract 5 (`tel`, `tessdata_best`) on full/partial ranges in separate parallel engine lanes; resume/cancel; preprocessing profiles (`none`, `deskew`, `contrast_clahe`, `textured_bold`); 300/400 DPI. | PyMuPDF, OpenCV, PaddleOCR worker subprocess, Tesseract CLI, PostgreSQL `ocr_runs`/`processing_jobs`/`ocr_blocks`. | **Keep & improve UX:** Separate OCR progress from proofreading progress; add safe single-page **Reprocess OCR** with candidate versioning & compare/accept/reject. |
| **Calibration Workflow** | `src/services/calibration_service.py`, `CalibrationSetupPanel.tsx`, `OcrProgressStrip` | OCR 5–10 sample pages starting at chosen body-text PDF page, proofread/approve them, harvest book-specific rules, then process remaining pages with learned corrections. | `Book` calibration columns, `OCRRun`, `CorrectionMemory`, `BookLanguageProfile`. | **Keep & clarify:** Keep full calibration workflow; move setup/controls out of cluttered permanent banners into contextual surfaces with clear explanations. |
| **Manual Correction & Block Proofreading** | `src/services/review_service.py`, `ReviewEditorPanel.tsx`, `SourcePageViewer.tsx`, `PinnedLineCrop.tsx`, `TeluguKeyboard.tsx` | Side-by-side scan overlay + line-by-line Telugu editor; immutable raw OCR + inline grapheme diff; dual-engine comparator word chips; layout roles (`paragraph`/`H1`/`H2`/`verse`/`ignore`); manual line insertion; born-digital text editing; undo/redo; on-screen InScript & Phonetic keyboard. | `ocr_blocks`, `review_edits`, `document_text_blocks`, `book_pages`. | **Keep & redesign:** Collapse 2 stacked toolbars into 1 clean action bar + contextual `More` menu; increase Telugu typography to 19–22 px; add Focus Mode; clarify Save vs Approve; make memory-promotion choice explicit per edit. |
| **Book-Specific Learning & Correction Memory** | `calibration_service.py` (`BookLanguageProfile`, `harvest_approved_book_corrections`, `apply_learned_corrections_to_page_blocks`), `correction_service.py`, `CorrectionMemoryPanel.tsx` | **Post-OCR** linguistic learning strictly isolated per book: (1) exact/joiner-stripped word & phrase rules (`book_only`), (2) approved book vocabulary & left/right bigrams (`BookLanguageProfile`), (3) recurring 1–2 char confusion patterns (`extract_recurring_char_patterns`). Never retrains neural-net weights live. | `book_pages (approved)`, `ocr_blocks`, `review_edits`, `correction_memory`, `TeluguLexicon`. | **Keep & surface clearly:** Rename tab to **Learning & Memory**; explicitly distinguish post-OCR contextual learning from offline visual model training; connect directly to **Reference Library** and **Reprocess OCR**. |
| **Reference Pages (Previously Corrected Pages)** | **NOT IMPLEMENTED** as a dedicated view/API. Only `PageRail` shows page numbers + status dots. | Let proofreaders revisit, search, filter, and compare previously corrected/approved pages of the current book without losing unsaved edits on the current page. | `book_pages`, `ocr_blocks`, `review_edits`, `document_text_blocks`, `correction_memory`, `training_samples`. | **Build (Phase 3):** New backend endpoints + dedicated **Reference Library** tab + non-destructive quick-reference overlay from Proofread view. |
| **Single-Page OCR Reprocess & Version Comparison** | **PARTIAL / UNSAFE:** `POST /books/{id}/ocr-runs` supports `page_range: {N..N}` + `force_rerun: true`, but has **no candidate isolation**, can silently hijack primary run selection in `get_page_review_payload()`, and has **no compare / accept / reject / restore UI or API**. | Safely rerun OCR on a single page using current book learning without overwriting or hiding existing manual corrections, compare old vs new, and accept/reject/restore. | `ocr_runs`, `ocr_blocks`, `review_edits`, `document_text_blocks`, `calibration_service`. | **Build (Phase 4):** Candidate-isolated reprocess API (`candidate_status: pending_review|accepted|rejected|superseded`), diff/compare endpoint, accept/reject/restore actions, compact dialog & comparison viewer. |
| **Dictionary & Spellcheck** | `src/services/dictionary_service.py`, `DictionaryPanel.tsx`, `QuickLookupDialog.tsx` | Search local 167 MB SQLite+FTS5 Telugu/English dictionary (C.P. Brown, Wiktionary, Janapada) + 186k-word lexicon; spellcheck pasted Telugu text; manage global `custom_dictionary_words`; quick lookup via `Ctrl/⌘+D`. | `models/lexicon/telugu_dictionary.sqlite`, `telugu_lexicon.tsv.gz`, `custom_dictionary_words`. | **Keep & integrate:** Add inline word-level "Add to Global Dictionary" option from proofreading editor; keep fast `Ctrl/⌘+D` lookup. |
| **Auto-Correct Page** | `src/services/lexicon_service.py` (`propose_page_autocorrections`), `ReviewEditorPanel.tsx` | Opt-in draft preview applying (1) active `correction_memory` rules, (2) 186k-word Telugu lexicon + visual OCR confusion scorer + vattu/joiner repair, (3) book-isolated sentence bigram context. Never auto-saves; has one-click `Revert Auto-Correct`. | `TeluguLexicon`, `SentenceContextModel`, `CorrectionMemory`. | **Keep & clarify:** Move into page tools / contextual action with clear explanation of what it uses and that it only drafts proposals for review. |
| **Visual OCR Training Dataset** | `src/services/training_service.py`, `review_service.py` (`_maybe_record_training_sample`), bottom card in `CorrectionMemoryPanel.tsx` | Opt-in (`book.training_consent`) line image crop capture on verified blocks + deduplicated page-split `.zip` export for **offline GPU fine-tuning** of PaddleOCR PP-OCRv5 & Tesseract 5 (`tesstrain`). | `training_samples`, `workspace/training_crops/`, `workspace/training_exports/`. | **Keep & clarify:** Never conflate `approved` pages with `training_samples` — show actual crop counts per page in Reference Library and clearly label offline GPU training vs live post-OCR learning. |
| **Save, Autosave & Sync** | **Reality verified:** **NO timer autosave exists today.** Drafts live in React state (`ReviewEditorPanel.tsx`) until manual Save/Approve (`beforeunload` + switch-book confirm guard). **"Auto-Sync"** (`autoSyncBlocks`) ONLY scrolls Scan ↔ Editor when clicking a line/box! | Persist human edits safely to PostgreSQL and keep scan overlay synchronized with editor lines. | `review_edits`, `document_text_blocks`, `scrollSync.ts`. | **Fix naming & improve:** Rename `Auto-Sync` → **Sync Scroll (Scan ↔ Editor)**; add **`Ctrl/⌘+S` Save Drafts** (saves without approving) + clear `"Saved"` / `"N unsaved"` status indicator + non-destructive local draft backup on navigation to Reference Library. |
| **Book Management (New / Switch / Manage / Delete)** | `ImportBookDialog.tsx`, `BookUploadForm.tsx`, `SwitchBookDialog.tsx`, orphaned `DeleteConfirmDialog.tsx`; `books` routes. | Upload PDFs, switch between books, inspect all books' OCR & approval progress, delete books (admin-protected on hosted Pi). | `books`, `book_pages`, `ocr_runs`, `LocalFilesystemStorage`. | **Improve (Phase 5):** Add prominent **New Book** button + guided multi-step wizard (Upload + PDF preview/page count → Metadata incl. subject/description/year → OCR defaults → Create & Start/Later) + **Manage Books** view with search/sort/progress & confirmed delete. |
| **Export (DOCX & UTF-8 TXT)** | `src/services/export_service.py`, `ExportPanel.tsx` | Generate validated page-preserving or editable-flow Telugu DOCX (with `Noto Serif/Sans Telugu`, `w:cs`, `te-IN`, TOC, `TeluguVerse`) or UTF-8 TXT, stitching multi-range runs + approved edits, with manifest sidecar JSON. | `python-docx`, `exports` table, `workspace/exports/`. | **Keep intact:** Preserve all export features and styling; refine card hierarchy to match new design system. |
| **Help, Shortcuts & Onboarding** | `ShortcutsDialog.tsx` (8 shortcuts + 4 guarantees). No help center, no tooltips/toggletips, no onboarding walkthrough. | Make every feature self-explanatory for first-time Telugu proofreaders without developer assistance. | Browser `localStorage`, native `<dialog>` & `popover`. | **Build (Phase 6):** Structured Help Center (10 guides), interactive toggletips (`?`) on key controls, dismissible first-time onboarding walkthrough, updated developer feature reference doc. |

---

## 3. Audit Findings: Clutter, Duplicates, Confusing Controls & Gaps

### A. Visual Clutter & Stacked Chrome
Currently, the Proofreading workspace stacks **4–5 horizontal bars** above the Telugu text:
1. `TopNavBar` (`52px`)
2. `OcrProgressStrip` (warning/calibration/continuation banner with 4–6 chips + 3–4 buttons)
3. `proofread-subbar` (`44px`: `☰ Pages`, page stepper, book approval bar, mobile switch)
4. `ReviewEditorPanel` primary toolbar (`engine select`, `Flagged Only`, `Next Issue`, `Auto-Correct Page`, status badge, `Approve Page`)
5. `ReviewEditorPanel` secondary toolbar (`Filter lines`, `A−`, `A+`, `Sync`, `Auto-Sync`, `Undo`, `Redo`, `+ Add Line`, `Approve Unflagged`, `Auto-Next`, `Flag Page`, `⌨`)

**Impact:** Roughly 18+ simultaneously visible buttons compete for attention, shrinking vertical reading space for Telugu literature.

### B. Duplicate & Redundant Controls
| Control | Currently Duplicated In | Resolution |
|---|---|---|
| On-screen Telugu Keyboard (`⌨`) | `TopNavBar` **and** `ReviewEditorPanel` sub-toolbar | Keep one toggle in the editor/utility menu (or header only), not both. |
| `Sync` + `Auto-Sync` | `SourcePageViewer` toolbar **and** `ReviewEditorPanel` sub-toolbar | Consolidate to a single clearly named **Sync Scroll** control on the viewer/workspace bar. |
| Page navigation (`← Page N / Total →`) | `proofread-subbar` **and** `SourcePageViewer` (conditionally hidden) | Single canonical page navigator in the left scan pane header + compact sub-bar / Focus Mode navigation. |
| OCR progress vs Proofreading progress | OCR progress scattered across `TopNavBar` pill, `OcrProgressStrip`, and `OcrRunnerDrawer`; approval progress only in `proofread-subbar` | Clean, single **Book Progress** summary showing two distinct indicators side by side: **OCR Processing: X / Y** and **Proofreading: A / Y** (with pending/failed/flagged counts). |
| Unused legacy components | `StudioChrome.tsx` (`CommitmentBar`, `WorkflowStepper`, `OverviewPanel`) and `DeleteConfirmDialog.tsx` are unused in `App.tsx` | Wire `DeleteConfirmDialog` into **Manage Books**; retire or reuse cleanly without breaking existing unit tests. |

### C. Confusing Names & Unexplained Controls
- **`Auto-Sync`:** Sounds like autosave or cloud sync, but actually means *auto-scroll opposite pane when clicking a line/box*. Rename to **Sync Scroll** with clear explanation.
- **`Fast Draft`:** Doesn't explain that it runs Tesseract 5 Telugu (~3–15 s/page, fast preliminary draft in parallel with PaddleOCR) vs full PaddleOCR accuracy.
- **`Re-apply Rules to Unreviewed`:** Doesn't clarify that it applies *book-only* learned rules to *unreviewed, human-untouched* pages while preserving approved pages and immutable raw OCR (and clearing stale rules if disabled).
- **`Auto-Correct Page`:** Doesn't clarify that it proposes draft edits from book memory + 186k Telugu lexicon + book bigram context without saving until reviewed.
- **`Flag Page`:** Doesn't explain that it saves current drafts and marks the page `Needs Attention` so it can be filtered later via the Flagged filter.
- **Per-edit memory checkbox:** Currently defaults `rememberByBlock` to `true` silently when a user edits a line. Better UX: explicit compact choice (**This line only** / **Remember for this book** / **Add word to global dictionary**), so a one-off typo fix is never accidentally promoted unless intended (while page approval still harvests confirmed patterns transparently).

### D. Typography, Theme & CSP Constraints
- **Telugu font size:** `.block-textarea-compact` is currently `1.02rem` (~16.3 px) with `line-height: 1.5`. Raising default Telugu proofreading size to **`20px` (`1.25rem`, user-adjustable 17–26px)** with **`line-height: 1.75`** improves legibility of Telugu *guninthalu* and *ottulu*.
- **Font loading & CSP:** `src/api/app.py` enforces `font-src 'self' data:` (zero external CDN requests, aligned with local-first privacy). We will keep local system/installed `Noto Serif Telugu` / `Noto Sans Telugu` stacks (and allow choosing Serif vs Sans in Settings) without violating CSP or adding external network calls.
- **Dark Theme:** Currently absent (`app.css` only has light theme tokens). Following **Modern Web Guidance**, we will implement `<meta name="color-scheme" content="light dark">` + tiny inline FOUC-prevention script in `frontend/index.html` + `light-dark()` CSS tokens (warm archival paper + muted forest green in light mode; comfortable charcoal + muted sage/green in dark mode) + 3-state **System / Light / Dark** selector in Settings.

### E. Missing Backend & Data Capabilities & Risks
1. **No Reference Library API:** Need read-only book-scoped endpoints (`GET /api/v1/books/{id}/references` and `GET /api/v1/books/{id}/references/{page_number}`) plus explicit `POST /api/v1/books/{id}/references/{page_number}/promote` (or existing `POST /ocr-blocks/{id}/edits` / dedicated rule creation) so users can inspect/search corrected pages, see actual `training_samples` presence per page, and promote specific corrections to book memory.
2. **No Candidate-Isolated Single-Page Reprocess API:** Need `POST /api/v1/books/{id}/pages/{n}/reprocess`, `GET .../reprocess/{run_id}/compare`, and `POST .../reprocess/{run_id}/decision` (`accept` | `reject` | `restore_previous`).
   - **Critical Risk Mitigated:** `get_page_review_payload()`, `_resolve_primary_run_id_for_page()`, `export_service._list_ranked_usable_ocr_runs()`, and `reapply_calibration_rules_to_unreviewed_pages()` MUST ignore `OCRRun`s where `config.get("candidate_status") in ("pending_review", "rejected", "superseded")` so an unaccepted or rejected candidate rerun can **never** overwrite or hijack a page's current text or exports!
3. **Missing Book Metadata Columns:** `books` lacks `subject` and `description`. Add nullable columns via non-destructive Alembic migration `0007_book_metadata_fields.py` (preserving 100% of existing book rows).
4. **Learning Transparency Risk:** Never misrepresent post-OCR rule/vocabulary/pattern learning as live OCR model weight retraining. Every UI label in Reprocess OCR, Reference Library, and Learning & Memory will accurately describe the actual mechanism.
5. **Large-Book Performance (400+ pages):** Keep `PageRail` virtualized, paginate/filter `GET /books/{id}/references` in SQL with indexed joins, keep `getPageReview` single-page scoped, and never load all 400 pages' blocks into browser state.

---

## 4. Phased Implementation Plan (Phases 2–7)

### Phase 2 — UX Architecture, Editorial Design System & Clean Proofread Workspace
- **Design System (`frontend/index.html`, `frontend/src/styles/app.css`):**
  - Implement Modern Web Guidance Light/Dark theme (`<meta name="color-scheme" content="light dark">`, FOUC-prevention script, `light-dark()` tokens: warm paper `#f7f4ec` / crisp white `#ffffff` / charcoal `#1a2421` / muted forest green `#1f6349` in light mode; charcoal `#161a18` / elevated `#1f2522` / soft sage `#5cb892` in dark mode).
  - Standardize buttons, inputs, dialogs, popovers, badges, and progress bars; elevate Telugu proofreading text to `20px` (`1.25rem`) with `1.75` line-height and Serif/Sans font toggle.
- **Navigation & Header (`TopNavBar.tsx`, `App.tsx`):**
  - Clean single-row header: Logo + Current Book Selector + **New Book** button + 5 primary tabs (**Proofread**, **Reference Library**, **Dictionary**, **Learning & Memory**, **Export**) + **Settings / Theme** popover + **Help** button.
  - Keep **Manage Books** accessible from the book selector menu (and header book controls) without crowding the 5 main tabs.
- **Separated Book-Level Progress (`BookProgressBar` / updated `OcrStatusBar.tsx`):**
  - Clearly separate **OCR Processing: X / Y pages** (with pending/failed counts & live telemetry when running) from **Proofreading: A / Y pages approved** (with flagged count). Eliminate duplicate progress bars.
- **Page Navigation (`PageRail.tsx`):**
  - Persist collapsed/expanded sidebar state in `localStorage`; add page-number search, OCR status + approval status + flag indicators, and `All / Pending / Approved / Flagged` filters.
- **Decluttered Proofreading Workspace (`SourcePageViewer.tsx`, `ReviewEditorPanel.tsx`, `App.tsx`):**
  - Collapse dual editor toolbars into **one clean primary bar** (**Save (`Ctrl+S`)**, **Undo**, **Redo**, **Approve Page**, **Approve & Next**, **Flag Page**, plus **Focus Mode** toggle & **Advanced (`⋯`)** contextual menu housing **Reprocess OCR**, **Auto-Correct Page**, **Apply Learned Rules**, **Add Missed Line**, **Approve Unflagged**, **Compare/Switch OCR Run**, **Toggle Keyboard**, **Font Size**, **Sync Scroll**, **Auto-Next**, **OCR Settings**).
  - Add clear `"Saved"` / `"N unsaved changes"` indicator and `Ctrl/⌘+S` save-without-approving shortcut.
  - Add **Full-Screen Scan** viewing toggle in `SourcePageViewer.tsx`.
  - Add **Distraction-Free Focus Mode** (hides top nav/progress bars, maximizes side-by-side scan + Telugu text).
  - Preserve unsaved page drafts in memory (`draftsByPageRef`) when switching to **Reference Library** or **Dictionary** and returning!
  - Upgrade per-line manual correction controls: explicit choice between **This occurrence only**, **Save to Book Memory**, or **Add word to Global Dictionary**; clearly distinguish High / Medium / Low confidence & Engine Disagreement (highlighting only items needing attention).

### Phase 3 — Book-Specific Reference Library (Backend + Frontend)
- **Backend (`src/services/reference_service.py`, `src/api/routes.py`, `src/api/schemas.py`):**
  - `GET /api/v1/books/{book_id}/references`: SQL-filtered list of pages in `book_id` with manual corrections, approvals, confirmed rules, or captured training crops. Filters: `q` (Telugu/text search in corrected & raw text), `status` (`all|approved|corrected|has_rules|has_training`), `correction_type`, `page_number`, pagination (`limit`/`offset`). Returns per-page summary: `page_number`, `review_status`, `edited_blocks_count`, `approved_blocks_count`, `learned_rules_count`, `training_crops_count`, `has_training_samples`, `matched_snippets`, `last_edited_at`.
  - `GET /api/v1/books/{book_id}/references/{page_number}`: Read-only full reference detail for a page: image metadata, every block's `raw_text`, `current_text` (corrected/approved), `is_edited`, `latest_action`, `edit_history`, `auto_applied_rules`, `has_training_crop`, plus all `CorrectionMemory` rules sourced from that page (`book_only` and any promoted `global_suggestion`).
  - `POST /api/v1/books/{book_id}/references/promote`: Explicitly promote a selected `incorrect_text → corrected_text` pair (with optional context & scope `book_only` or `global_suggestion`) into `correction_memory` without mutating page text.
- **Frontend (`ReferenceLibraryPanel.tsx`, `ReferencePageViewer.tsx`):**
  - Dedicated **Reference Library** view (and quick-reference slide-over from Proofread so page 35 edits stay intact while checking page 5/12/18!).
  - Search within corrected Telugu text, filter by page number / approval status / correction type / has training crops, see exact counts (never conflating approved pages with training crops).
  - Read-only **Reference Page Viewer** showing: original scan image, Raw OCR vs Corrected Telugu text with inline grapheme diff, revision history, learned rules from that page, training crop badge, **"Promote to Book Memory"** button, and explicit **"Open Page for Editing"** button.

### Phase 4 — Individual Page OCR Reprocessing with Safe Versioning & Comparison
- **Backend (`src/services/reprocess_service.py`, `src/services/ocr_service.py`, `src/services/review_service.py`, `src/services/export_service.py`, `src/api/routes.py`, `src/api/schemas.py`):**
  - **Candidate isolation guard:** Exclude `OCRRun`s with `config["candidate_status"] in ("pending_review", "rejected", "superseded")` from default run resolution in `review_service.py`, `export_service.py`, and `calibration_service.py` so existing manual corrections and approved text are **100% protected** during and after a rerun.
  - **Granular supported learning options in `apply_learned_corrections_to_page_blocks()`:** Allow toggling each genuinely supported stage independently (`apply_book_rules=True`, `use_book_vocab_context=True`, `apply_char_patterns=True`), all backed by real `BookLearningContext` logic.
  - `POST /api/v1/books/{book_id}/pages/{page_number}/reprocess`: Queues a single-page candidate OCR run (`run_phase="page_reprocess"`, `candidate_status="pending_review"`, `previous_primary_run_id=...`) on the dual-lane `OCRJobExecutor` using selected engine, DPI, preprocessing profile, and supported book-learning toggles.
  - `GET /api/v1/books/{book_id}/pages/{page_number}/reprocess/{candidate_run_id}/compare`: Compares previous OCR raw text + current manually corrected/approved text vs candidate new raw OCR + post-OCR learned text + `applied_rules` + line-by-line diff metrics.
  - `POST /api/v1/books/{book_id}/pages/{page_number}/reprocess/{candidate_run_id}/decision`:
    - `accept`: marks candidate `accepted`, records `previous_primary_run_id` + snapshots prior `DocumentTextVersion` if needed, updates page's active `DocumentTextBlock`s to candidate blocks (preserving old `OCRRun`/`OCRBlock`/`ReviewEdit` rows intact!), and returns updated page review.
    - `reject`: marks candidate `rejected`; zero changes to page text or edits.
    - `restore_previous`: restores `DocumentTextBlock`s from `previous_primary_run_id` and marks accepted candidate `superseded`.
  - Also list any pending/recent candidate runs for the page in `PageReviewResponse` (or dedicated list) so refreshing the browser mid-rerun or before deciding never loses the candidate!
- **Frontend (`ReprocessPageDialog.tsx`, `ReprocessCompareDialog.tsx`):**
  - Discoverable **Reprocess OCR** action in page controls, page rail context menu, and editor Advanced (`⋯`) menu.
  - Compact dialog showing Page N, default engine, preprocessing/DPI, and only genuinely supported learning checkboxes (default enabled) with an honest note explaining post-OCR book learning vs offline visual retraining.
  - Live progress indicator while reprocessing → automatic transition to **Compare New OCR vs Existing** modal showing Original OCR, Current Manual/Approved Text, New Candidate OCR, Applied Book Rules, and Diff, with explicit **Accept New OCR**, **Reject Candidate**, and **Restore Previous Version** actions (with clear warning if the page already has manual corrections or is approved).

### Phase 5 — New Book Wizard & Manage Books Screen
- **Database & Backend (`alembic/versions/0007_book_metadata_fields.py`, `src/db/models.py`, `src/services/book_service.py`, `src/api/routes.py`, `src/api/schemas.py`):**
  - Add nullable `subject: str | None` and `description: str | None` columns to `books` (`0007_book_metadata_fields.py`), expose on `POST /api/v1/books`, `BookSummaryResponse`, and add `ocr_covered_pages_count` to `BookSummaryResponse` (computed in 1 grouped SQL query in `list_books_with_counts()` so **Manage Books** displays accurate **OCR completion** AND **Approval completion** for 400-page books in O(1) SQL!).
- **Frontend (`NewBookWizardDialog.tsx`, `ManageBooksPanel.tsx`):**
  - Prominent **＋ New Book** button in the header and book switcher.
  - Guided 4-step wizard:
    1. **Upload PDF:** Drag & drop / browse, client-side PDF validation, file size, client-side page count & Page 1 thumbnail preview via lazy-loaded `pdfjs-dist`!
    2. **Book Details:** Title, Author, Language (`Telugu (te)`), Subject/Category, Publication Year (optional), Orthography Profile, Description (optional), Training Crop Consent.
    3. **Processing Preferences:** Sensible defaults (Calibration 5 pages / Full Book / Later; Engine selection).
    4. **Create & Launch:** Creates isolated book, then lets user **Start OCR Now**, **Start 5-Page Calibration**, or **Open Book & Start Later**.
  - **Manage Books Dialog/View:** Searchable, sortable table/cards showing Title, Author, Subject, Total Pages, OCR Completion bar, Approval Completion bar, Last Modified, Status, Open/Switch button, and Confirmed Delete (`DeleteConfirmDialog` — cleanly handles `401/403` admin-auth notice when hosted publicly on Pi).

### Phase 6 — Discoverability, Contextual Help, Onboarding & Feature Documentation
- **Help & Toggletip System (`HelpTip.tsx`, `HelpCenterDialog.tsx`, `OnboardingWalkthrough.tsx`):**
  - Accessible `HelpTip` toggletip component (native `popover` + `aria-expanded` fallback per Modern Web Guidance) attached to key controls (`Sync Scroll`, `Fast Draft`, `Re-apply Rules`, `Auto-Correct Page`, `Flag Page`, `Reprocess OCR`, `Save to Book Memory`) with accurate **What it does / When to use / Data safety** copy.
  - **Help Center Dialog** covering all 10 user guides (Getting Started → Creating a Book → Uploading & OCR → Proofreading → Manual Corrections → Book-Specific Learning → Reference Library → Reprocessing a Page → Dictionary → Exporting) plus Keyboard Shortcuts (`Ctrl+/` and `?`) and Data Guarantees.
  - **First-Time Onboarding Walkthrough:** Non-blocking, skippable, persisted in `localStorage` (`telugu_digitizer_onboarding_done`), reopenable anytime from Help.
- **Developer Documentation (`docs/22-feature-reference.md`):**
  - Complete feature map: every visible user action → Frontend component → Backend endpoint → DB tables affected → Dependencies → Reversibility → Side effects.

### Phase 7 — Comprehensive Automated Testing & Verification
- **Backend (`pytest -v` against PostgreSQL with `0007` migration):**
  - Reference Library search, filter, read-only detail, accurate `has_training_samples` reporting, explicit rule promotion, strict book isolation.
  - Single-page Reprocess OCR: candidate isolation (manual corrections & exports untouched while pending), book-learning rules applied during candidate rerun, compare payload accuracy, Accept → Restore Previous → Reject lifecycle, failed rerun safety.
  - New Book metadata (`subject`, `description`, `publication_year`) + `ocr_covered_pages_count` + 400-page book performance test (`list_books_with_counts`, `GET /references`, `GET /pages`).
- **Frontend (`vitest` + `tsc --noEmit && vite build`):**
  - Unit & integration tests for `ReferenceLibraryPanel`, `ReprocessPageDialog` + `ReprocessCompareDialog`, `NewBookWizardDialog`, `ManageBooksPanel`, `HelpCenterDialog` + `OnboardingWalkthrough`, Light/Dark theme persistence, Focus Mode, `Ctrl+S` save-draft, and responsive layout checks.
- **Browser Visual Verification:** Visually verify Light & Dark themes, Proofread workspace, Reference Library, Reprocess Compare, and New Book Wizard in Chrome before finalizing.
