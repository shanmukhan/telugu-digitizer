# Performance & Issues Review — 2026-12-20

> **Status:** Complete — all 5 audit batches documented and all Priority 1 & Priority 2 fixes implemented and verified (`67 passed` backend `pytest`, `42 passed` frontend `vitest`, clean `tsc --noEmit && vite build`, `bash -n deploy/raspberry-pi/install.sh`).  
> **Baseline commit:** `544cc99` (refactor: fix OCR correction learning pipeline…)  
> **Method:** Source audit + live Pi log telemetry + targeted architecture-preserving fixes + automated regression tests. Severity: 🔴 High · 🟠 Medium · 🟡 Low.  
> **Deployment context:** Raspberry Pi 5 (8 GB, aarch64, Debian 13), PostgreSQL 17, single uvicorn worker on `127.0.0.1:8085` behind Apache `/telugu/`.

## Batch Log
| Batch | Area | Status |
|---|---|---|
| 1 | OCR pipeline & background executor (`ocr_service.py`, `paddle_*`, `tesseract_provider.py`) | ✅ done (19:45) |
| 2 | Review / correction / calibration services | ✅ done (19:58) |
| 3 | API, DB models/indexes, export, lexicon, learning edge cases | ✅ done (20:10) |
| 4 | Frontend & deployment | ✅ done (20:22) |
| 5 | Prioritized summary & fix tracking | ✅ done (20:22) |

---

## Batch 1 — OCR Pipeline & Background Executor

### Live evidence from the Pi (`~/telugu-digitizer/workspace/logs/telugu-digitizer.log`, parsed 2026-12-20)
| Engine | Pages logged | Median `recognize()` | p95 | Max |
|---|---|---|---|---|
| PaddleOCR PP-OCRv5 (`paddle_ppocrv5_te`) | 416 | **139.0 s** | 150.6 s | **162.7 s** |
| Tesseract 5 (`tesseract_tel_best`) | 395 | **14.1 s** | 16.7 s | 104.4 s |

- Peak worker RSS logged: 816 MB. Auto-applied learned blocks so far: 634. Errors in log: 2 failed OCR pages, 2 crash recoveries, 4 API errors.
- Workspace size: 241 MB; disk 3% used (no storage pressure).
- Implication: a 406-page book with both engines currently takes ≈ 406 × (139 + 14) s ≈ **17.3 hours**, executed strictly serially.
- Note: docs/UI still advertise Tesseract at "~0.4 s/page" and Paddle at "~90 s/page" (`OcrRunnerDrawer.tsx`, `CalibrationSetupPanel` hints, `docs/19…`). Real Pi numbers are ~35× and ~1.5× slower respectively — the UI estimates should be updated so users aren't misled.

### Findings

#### 🔴 P1-1. PaddleOCR page timeout has only ~10 % headroom
- `src/core/config.py:68` → `ocr_page_timeout_sec = 180`; `IsolatedPaddleOCRProvider.recognize()` (`src/ocr/paddle_worker.py:281`) enforces it per page.
- Observed max is 162.7 s and p95 150.6 s **excluding cold start**. The very first page after a (re)spawn also pays model-load time inside the same RPC, and slower/denser pages (or thermal throttling on the Pi) will cross 180 s → worker killed, page marked failed, worker respawned (cold start again), cascading failures.
- **Fix:** raise `OCR_PAGE_TIMEOUT_SEC` to ~420 s on ARM (or make timeout = `max(180, 3 × rolling_median)`), and give the first page after spawn an extra warm-up allowance (send `{"cmd":"meta","warmup":true}` with its own long timeout before the first `recognize`).

#### 🔴 P1-2. Single global worker serializes engines — fast Tesseract drafts wait ~16 h behind Paddle
- `OCRJobExecutor.__init__` (`src/services/ocr_service.py:258`) → `ThreadPoolExecutor(max_workers=1)`. A dual-engine request creates two runs; Tesseract's run cannot start until Paddle's entire page range finishes.
- Pi 5 has 4 cores, but Paddle is pinned to 1 thread on ARM (`paddle_provider.py` `cpu_threads = 1`) and Tesseract is a separate subprocess, so 3 cores idle during Paddle runs.
- **Fix (low risk):** use two lanes — one lane for Paddle (memory-heavy, 1 at a time) and one for Tesseract (subprocess, ~100–200 MB). Users would get a full-book Tesseract draft in ~1.6 h while Paddle continues. Alternatively interleave per page (Tesseract page N, then Paddle page N) so both runs progress.

#### 🟠 P1-3. Tesseract is ~14 s/page on the Pi because it runs single-threaded on ~35 MP images
- `install.sh:107` sets `OMP_NUM_THREADS=1` globally; the Tesseract subprocess inherits it (`tesseract_provider.py` `subprocess.run(cmd…)` with default env), so Tesseract's OpenMP LSTM runs on 1 core even when nothing else is running.
- Pages are rendered at 300 DPI with `max_render_pixels = 25_000_000` (`config.py:67`); the Amuktamalyada scans are ~4963×7017 px. Tesseract layout analysis cost scales with pixel count; Telugu body text is already ~60–90 px x-height at that resolution (well above Tesseract's ~20–40 px optimum).
- **Fix:** pass `env={**os.environ, "OMP_THREAD_LIMIT": "3"}` to the Tesseract subprocess when the Paddle lane is idle (or always, if P1-2 lanes are introduced with care), and optionally downscale to a target long side (~3500 px) for Tesseract only, recording the effective DPI in `config`. Expect ≈2–3× faster drafts.

#### 🟠 P1-4. PaddleOCR server detector on ARM is the dominant cost (≈139 s/page)
- `PP-OCRv5_server_det` + `text_det_limit_side_len=1280` (`paddle_provider.py`) at 1 CPU thread.
- **Options (must stay explicit, never silent model swaps):**
  1. Re-test multi-threading on the current `paddlepaddle==3.3.1` build with `cpu_threads=2` inside the isolated worker (crash containment now exists, so a segfault no longer kills the API). Even 2 threads would roughly halve page time.
  2. Offer an *explicit, recorded* `PP-OCRv5_mobile_det` option on ARM (typically several × faster); keep `server_det` as default for accuracy and record `model_id` per run as today.
  3. `onnxruntime 1.32.0` is already installed in the venv — PaddleX high-performance inference (ONNX backend) is worth a benchmark on aarch64.

#### 🟠 P1-5. Per-page learning overhead re-reads the whole book's approved history (introduced with the learning fix)
- In `OCRJobExecutor.execute_run()` each processed page calls `harvest_approved_book_corrections(db, book)` (full scan of all approved pages → blocks → all `review_edits` → all `book_only` rules) and then `apply_learned_corrections_to_page_blocks()`, which calls `build_book_language_profile()` (the same scans again) plus a fresh `correction_memory` query and `extract_recurring_char_patterns()`.
- Cost grows as O(approved_pages × blocks) **per page**. For a 400-page book with 300 approved pages (~9k blocks, ~20k edits) this loads tens of thousands of ORM rows twice per page — roughly 1–3 s per page on the Pi. Negligible next to Paddle (139 s) but a 10–20 % slowdown for Tesseract (14 s), and worse once Tesseract is optimized (P1-3).
- **Fix:** build the rule index + `BookLanguageProfile` once per run and refresh only when a cheap signature changes (`count(approved pages)`, `max(review_edits.created_at)` for the book, `count/sum(correction_memory)` for the book) — the same pattern `build_sentence_context_model()` already uses. Run the full harvest once at run start, then only `harvest_approved_book_corrections(page_ids=[newly approved])`.

#### 🟠 P1-6. Concurrent harvesting can create duplicate `correction_memory` rows
- Harvest now runs from both API threads (page approval in `update_page_review_status` / `batch_save_and_approve_page`) and the OCR worker thread (`execute_run`). Deduplication is in-memory per call; `correction_memory` has no unique constraint on `(book_id, scope, incorrect_text, corrected_text, left_context, right_context)` (`src/db/models.py:243–283`).
- Two overlapping transactions can insert the same rule twice → inflated `learned_word_rules_count`, double-counted evidence.
- **Fix:** add a partial unique index for `scope='book_only'` (with `COALESCE` on contexts) and use `INSERT … ON CONFLICT DO UPDATE SET approved_count = approved_count + 1`, or serialize harvest per book with `pg_advisory_xact_lock(hashtext(book_id))`.

#### 🟡 P1-7. Rendering/encoding overhead per page
- `_ensure_page_image_path()` encodes full-resolution PNGs with default zlib (`pix.tobytes("png")`) and, for non-default DPI keys, re-hashes the PNG from disk with `sha256_file()` on every reuse (`ocr_service.py` dpi-variant branch). On 25–35 MP pages each PNG is tens of MB.
- Preprocessing profiles (`_apply_preprocessing_profile`) duplicate the entire deskew/contour block for `deskew` and `textured_bold` (≈40 identical lines) — maintenance risk rather than speed.
- **Fix:** persist the SHA for derived renders (or skip hashing when not needed for provenance), use faster PNG compression (`compress_level=1`) for intermediate OCR inputs, and extract a shared `_estimate_skew_angle()` helper.

#### 🟡 P1-8. Cancellation granularity
- `cancel_run()` (`ocr_service.py`) is cooperative and checked between pages; a Paddle page can still run ~150 s after the user clicks Cancel, and the isolated worker is not interrupted. Acceptable, but the UI should say "cancelling after current page (~2–3 min)" to avoid repeated clicks.

---

## Batch 2 — Review, Correction Memory & Calibration Services

#### 🔴 P2-1. "Re-apply Rules to Unreviewed" is a synchronous request that can exceed Apache's proxy timeout
- `POST /api/v1/books/{id}/calibration/reapply-unreviewed` → `reapply_calibration_rules_to_unreviewed_pages()` (`calibration_service.py`) loops over **every** unreviewed OCR'd page in the request thread. Per page it runs `_resolve_primary_run_id_for_page()`, loads blocks + edits, then `apply_learned_corrections_to_page_blocks()`, which **re-queries all book rules and rebuilds the full `BookLanguageProfile` (all approved pages → blocks → edits) for each page** (same root cause as P1-5).
- On a 406-page book with ~300 unreviewed pages and a growing approved set, this is O(pages × approved_blocks) inside one HTTP request. Apache proxies `/telugu/` with `timeout=300` (`rpi-setup/.../lahari.org.conf.tmpl`), so the browser can get a `502` while the backend keeps working and finally commits everything in one huge transaction.
- **Fix:** build the rule index, lexicon handle, char patterns and `BookLanguageProfile` **once** per call and pass them into a lower-level `_apply_with_context(...)`; batch-load blocks/edits for all target pages in 2 queries; commit per N pages; or turn it into a background job (`ProcessingJob(job_type="reapply")`) with progress like OCR runs.

#### 🔴 P2-2. Training-crop capture decodes the full page image once per block
- `_maybe_record_training_sample()` (`review_service.py:449–520`) calls `ensure_page_image_rendered()` and `Image.open(img_path)` **for every block**, then crops one line. It is invoked per block from `submit_block_edit()` and from `batch_save_and_approve_page()` (for each edited block *and* each remaining block approved via `approve_remaining_blocks`), plus once per block in `set_book_training_consent(harvest_existing=True)`.
- Pi page PNGs are ~25–35 MP; decoding one takes ~0.5–2 s. Approving a 30-line page with training consent on can therefore take **15–60 s**, and retro-harvesting a 400-page book takes hours inside one HTTP request. There is also one `SELECT TrainingSample` per block (N+1).
- **Fix:** open the page image once per page and crop all blocks from the same in-memory image (group blocks by `book_page_id`); preload existing `TrainingSample` rows by `image_crop_storage_key IN (...)`; move bulk retro-harvest to a background job.

#### 🟠 P2-3. `GET /books/{id}/calibration` became expensive (called on every book refresh)
- `get_book_calibration_status()` now calls `build_book_language_profile(db, book)` only to report `book_vocab_size` (`calibration_service.py`, status payload). The frontend calls this endpoint inside `refreshBookDetail()` (`App.tsx:447–456`), which runs on book open, after OCR progress every 4 pages (`App.tsx` poll loop), after page approval, and after memory-recording edits.
- It also runs `derive_book_processing_state()`, `_first_uncovered_page_in_range()` (DISTINCT join over `ocr_blocks`), several counts, and a full `book_only` rule scan.
- **Fix:** compute `book_vocab_size` from the cached profile (see P1-5 signature cache) or drop it from the hot status endpoint; consider a single aggregated SQL for the counts.

#### 🟠 P2-4. Correction-memory conflict detection is global, producing false conflicts across books
- `_compute_active_conflicts()` (`correction_service.py:1083–1104`) groups **all active rules of all books** by `normalized_incorrect`. With `memory_scope` now defaulting to `book_only`, Book A's `పస్తకం → పుస్తకం` and Book B's `పస్తకం → గ్రంథం` are reported as a "conflict" in the Correction Memory panel even though they can never interact.
- It is also recomputed in full on every `list_corrections_enriched()` call.
- **Fix:** key conflicts by `(book_id if scope == 'book_only' else 'global', normalized_incorrect)` and only flag a book rule as conflicting with global rules *or* other rules of the same book.

#### 🟠 P2-5. Page review loads every active rule (all books' global suggestions) per page view
- `get_page_review_payload()` (`review_service.py:303–315`) selects all active `correction_memory` rows with `scope='global_suggestion' OR book_id = current` on every page navigation, then builds the in-memory index. Fine today; grows linearly with global memory and is repeated for every page turn and every `propose_page_autocorrections()` call (`lexicon_service.py:985–999`, which also calls `get_page_review_payload()` internally → the rules are loaded twice per auto-correct request).
- **Fix:** cache the per-book suggestion index keyed by a `(count, max(updated_at))` signature, and let `propose_page_autocorrections()` reuse the index built by the review payload.

#### 🟡 P2-6. Orphan crop files on rollback
- `_maybe_record_training_sample()` writes the PNG to disk before the DB transaction commits; if the surrounding request later fails/rolls back, `training_crops/<book>/<block>.png` remains without a `TrainingSample` row. Low impact (overwritten on retry), but a cleanup pass in `training_service` would keep exports consistent.

#### ✅ Verified OK in this batch
- `batch_save_and_approve_page()` stays within the 25-statement SQL budget (`tests/test_audit_pipeline_and_review.py::test_perf01_perf02_and_ocr05_sql_budget_cache_and_bbox_comparator` passes after page-scoped harvesting).
- `list_book_ocr_runs()` is a single joined query; comparator matching is O(lines²) per page (~30×30) — acceptable.
- Frontend run polling (`App.tsx` ~1.5 s, book detail refresh every 4 pages) is reasonable.

---


## Batch 3 — API, Database Indexes, Export, Lexicon & Learning Edge Cases

### Findings

#### 🔴 P3-1. BUG: Editing an unrelated word on an auto-applied line silently kills valid learned rules
- `submit_block_edit()` (`src/services/review_service.py:625–640`) and `batch_save_and_approve_page()` (`src/services/review_service.py:1178–1195`) check `if action == "corrected" and edited_text.strip() != latest_edit.edited_text.strip():` and then increment `cm.rejected_count += 1` for **every** `correction_id` in `latest_edit.applied_rules`.
- Because `apply_learned_corrections_to_page_blocks()` (`src/services/calibration_service.py:1013`) requires `rejected_count == 0`, if calibration auto-applied a valid fix `పస్తకం → పుస్తకం` on `"ఇది పస్తకం కధ"` and the reviewer fixes the unrelated word `కధ → కథ` while **keeping** `పుస్తకం`, the valid rule `పస్తకం → పుస్తకం` gets `rejected_count = 1` and is permanently silenced for the rest of the book!
- **Fix:** inspect each `rule_item` in `latest_edit.applied_rules` individually — only increment `rejected_count` on a rule if its `replacement` was removed (or its `original` was restored) in `edited_text`; if the reviewer kept the rule's `replacement`, do not penalize it (treat it as accepted).

#### 🔴 P3-2. BUG: `harvest_approved_book_corrections()` inflates `approved_count` on repeated calls & double-counts page approvals
- In `harvest_approved_book_corrections()` (`src/services/calibration_service.py:727–790`), deduplication tracks `seen_from_block` using only `r.source_ocr_block_id` on `CorrectionMemory`. When two approved blocks fix the same `(incorrect_text, corrected_text, left_context, right_context)`, they share one row whose `source_ocr_block_id` is only the first block's ID.
- On every subsequent full-book harvest (called on every OCR page in `execute_run()`, on `complete_book_calibration()`, and on `reapply_calibration_rules_to_unreviewed_pages()`), the 2nd..Nth blocks miss `seen_from_block` and increment `existing_match.approved_count += 1` repeatedly — producing phantom `approved_count` growth and spurious DB writes.
- Additionally, `batch_save_and_approve_page()` and `submit_block_edit()` call `create_correction_memory_entry()` (incrementing an existing rule) and immediately call `harvest_approved_book_corrections(page_ids=[page.id])`, double-incrementing `approved_count` for the same edit.
- **Fix:** when harvesting the whole book (`page_ids is None`), compute distinct source blocks per `rule_key` and set `approved_count = max(existing.approved_count, len(source_blocks))` (strictly idempotent while preserving manual UI approvals). Pass `skip_block_ids` from `batch_save_and_approve_page()` / `submit_block_edit()` for blocks whose edits were just recorded to correction memory.

#### 🔴 P3-3. BUG: Disabling/rejecting a rule leaves stale `auto_applied` text on unreviewed pages after Re-apply
- `reapply_calibration_rules_to_unreviewed_pages()` (`src/services/calibration_service.py:1305–1385`) skips blocks when `apply_learned_corrections_to_page_blocks()` produces zero rules (or when zero active rules remain for the book).
- If a user auto-applied a faulty rule to unreviewed pages, then disabled/rejected/deleted that rule and clicked **Re-apply Learned Rules to Unreviewed Pages**, those unreviewed blocks retain the stale auto-applied text indefinitely instead of reverting cleanly to `ocr_blocks.raw_text`.
- **Fix:** for any human-untouched block whose previous `auto_applied` text differs from `blk.raw_text` and now yields no active rules, append a clearing `ReviewEdit(action='auto_applied', edited_text=blk.raw_text, applied_rules=[])`, and update `review_service.py:374` so `auto_applied_flag` is `True` only when `applied_rules` is non-empty or `current_text != raw_text`.

#### 🟠 P3-4. `set_book_training_consent(harvest_existing=True)` and `batch_save_and_approve_page()` cause O(blocks) PNG decodes and N+1 SQL
- Extending P2-2: `set_book_training_consent(harvest_existing=True)` (`src/services/training_service.py:118–132`) iterates over every human-verified block across the whole book without grouping by page and decodes the 25–35 MP page PNG once per block; on 50+ approved pages (~1,500 blocks) this takes 10+ minutes and times out Apache.
- `batch_save_and_approve_page()` (`src/services/review_service.py:1185–1195`, `1242–1250`) also runs one `SELECT CorrectionMemory` per `auto_applied` block instead of one batched query.
- `export_visual_training_dataset()` (`src/services/training_service.py:424`) reads the entire ZIP archive into RAM (`out_path.read_bytes()`) solely to compute SHA-256 instead of streaming via `sha256_file(out_path)`.
- **Fix:** add an optional `page_image` + `existing_samples_by_key` batch path to `_maybe_record_training_sample()` (opening each page PNG once per page and preloading `TrainingSample` rows in one `IN` query); batch `CorrectionMemory` feedback updates in `batch_save_and_approve_page()`; use `sha256_file(out_path)`.

#### 🟠 P3-5. `search_corrections()` missing joiner-stripped lookup parity with `build_suggestion_index()`
- `build_suggestion_index()` (`src/services/correction_service.py:611–636`) strips spurious ZWNJ/ZWJ joiners via `strip_telugu_joiners_for_lookup()`, but `search_corrections()` (`src/services/correction_service.py:534–558`) only checks `{target_nfc, raw_trimmed, norm_target}`. Direct API queries (`/api/v1/corrections/search`) with a Tesseract joiner-artifact token miss matching rules.
- **Fix:** include `strip_telugu_joiners_for_lookup(norm_target)` in `search_corrections()` lookup forms and post-match comparison.

#### 🟠 P3-6. Missing PostgreSQL composite indexes on high-frequency query paths
- Inspected `src/db/models.py` and `alembic/versions/0001–0005`:
  - `book_pages` lacks `ix_book_pages_book_review_status (book_id, review_status)` — hit on every book list, calibration status, profile build, and harvest.
  - `correction_memory` lacks `ix_correction_memory_book_scope_status (book_id, scope, status)` — hit on every OCR page, review payload, and calibration check.
  - `training_samples` lacks `ix_training_samples_book_allowed (book_id, allowed_for_training)` and `ix_training_samples_book_crop_key (book_id, image_crop_storage_key)` — hit on every training crop capture/summary/export.
  - `exports` lacks `ix_exports_book_created (book_id, created_at)` — hit on `list_book_exports`.
  - `review_edits` lacks `ix_review_edits_action_block (action, ocr_block_id)` — hit on `get_book_calibration_status()` `auto_applied_blocks_count`.
- **Fix:** add indexes in `src/db/models.py` and create Alembic migration `0006_performance_indexes.py`.

#### 🟠 P3-7. Extra DB/HTTP work in `list_books_with_counts`, `get_book_pdf`, and `dictionary_service`
- `list_books_with_counts()` (`src/services/book_service.py:394–418`) batches page counts and runs, then calls `derive_book_processing_state()` per book, triggering an N+1 `COUNT(book_pages)` SQL query per book even when `calibration_start_page` and `calibration_end_page` are unset (where `approved_by_book[book.id]` already holds the exact answer).
- `get_book_pdf()` (`src/api/routes.py:478–493`) sets `ETag` and `Cache-Control` but does not check `If-None-Match` (unlike `get_page_image()`), re-streaming multi-MB PDFs on revalidation; neither endpoint strips weak `W/` ETag prefixes added by reverse proxies (`mod_deflate`/Apache).
- `dictionary_service.py`: `_load_custom_context(db)` (`:83–89`) rebuilds a `SentenceContextModel` from PostgreSQL on every lookup/spellcheck; `check_telugu_text()` (`:554–573`) calls `lex.suggest_word()` and then `_suggest_alternatives()`, which invokes `lex.suggest_word()` a second time on the exact same unknown token.
- **Fix:** pass `approved_pages_count` into `derive_book_processing_state()`; handle `If-None-Match` (including `W/` normalization) on both `get_book_pdf` and `get_page_image`; cache custom dictionary context by `current_sentence_context_epoch()` and pass the already-computed `best` suggestion into `_suggest_alternatives()`.

#### 🟡 P3-8. `TeluguLexicon` memory footprint (`delete1_index`) on 8 GB Pi
- `models/lexicon/telugu_lexicon.tsv.gz` has **186,086** words (`903 KB` compressed); `telugu_dictionary.sqlite` is `167 MB`.
- `TeluguLexicon._populate()` (`src/services/lexicon_service.py:392`) builds `delete1_index` for top 100k words (creating ~700k+ Python dict entries, ~150–250 MB RSS in the API process) and prewarms it on startup when `APP_PREWARM_LEXICON=true`. Acceptable on an 8 GB Pi 5 (combined API + Paddle peak stays ~1–1.2 GB), so no destructive pruning needed right now — worth monitoring if worker count ever increases.

#### 🔴 P3-9. BUG (caught during regression testing): `harvest_approved_book_corrections()` resurrected disabled/rejected rules
- `harvest_approved_book_corrections()` (`src/services/calibration_service.py`) previously preloaded only `CorrectionMemory.status == "active"`. When a user explicitly disabled or rejected a harvested rule in Correction Memory and then ran **Re-apply Learned Rules to Unreviewed Pages** (or OCR'd subsequent pages), the harvest saw no active row for that `(incorrect, corrected, context)` pair on the earlier approved page and silently re-inserted a brand-new `status="active"` copy.
- **Fix:** preload `status IN ('active', 'disabled', 'rejected')` for the book and never reactivate or re-insert rules that have an explicit `disabled`/`rejected` tombstone.

#### ✅ Verified OK in this batch
- `GZipMiddleware(minimum_size=1000)` is already enabled in `src/api/app.py:441`.
- `SlidingWindowRateLimiter` (`src/common/rate_limit.py`) is thread-safe with bounded `max_keys=8192` and automatic stale-key pruning.
- `export_service.py` projects scalar columns (avoiding JSONB hydration), releases the `python-docx` DOM before streaming `ET.iterparse` XML validation, and prefers human-approved runs cleanly over unreviewed `auto_applied` runs.
- `upload_book` (`src/api/routes.py:259–327`) streams uploads in 1 MiB chunks to disk with live SHA-256 hashing and defers 300 DPI rendering for >10-page books.


---

## Batch 4 — Frontend & Raspberry Pi Deployment

### Findings

#### 🔴 P4-1. BUG: Approving/editing an `auto_applied` block leaves stale "Auto-Applied" badge in UI
- `App.tsx:998–1025` optimistically updates `current_text`, `latest_action`, `is_edited`, and `edit_history` inside `handleSaveBlockEdit()`, **but leaves `auto_applied_flag: true` and `auto_applied_rules` untouched**.
- `ReviewEditorPanel.tsx:120` checks `Boolean(block.auto_applied_flag || block.latest_action === "auto_applied")`, so the block continues showing the `⚡ Auto-Applied (Calibration)` badge and stays flagged after the reviewer approves or edits it until a full page reload.
- **Fix:** clear `auto_applied_flag: false` and `auto_applied_rules: []` in the optimistic update.

#### 🟠 P4-2. BUG: Client-side conflict fallback in `CorrectionMemoryPanel` recreates cross-book false conflicts
- `CorrectionMemoryPanel.tsx:287–294` and `:491–496` aggregate active targets across `items` solely by `normKey` (ignoring `scope === "book_only"` and `book_id`). Even with backend `P2-4` fixed, the UI would still highlight isolated Book A vs Book B `book_only` rules as conflicts.
- **Fix:** rely on backend `item.has_conflict` and scope any client-side fallback by `scope`/`book_id` identically to the backend.

#### 🟠 P4-3. Redundant `getPageReview` fetch on auto-advance & background-tab OCR polling churn
- `App.tsx:1244–1271`: when `autoAdvancePage` is enabled (default), `handleBatchSaveAndApprovePage()` fetches `refreshReview()` for the *just-approved* page and immediately calls `setSelectedPageNumber(nextPending.page_number)`, discarding the first review payload and issuing a second `getPageReview` request.
- `App.tsx:504–590`: OCR status polling fires every `1.5 s` continuously even when `document.hidden === true` (background tab). Over a long Paddle run this generates tens of thousands of unnecessary API requests.
- **Fix:** skip fetching `refreshReview` for the old page when auto-advancing to a different page; slow polling to `8 s` while `document.hidden` (waking immediately on `visibilitychange`).

#### 🟠 P4-4. No next-page image prefetching in `SourcePageViewer`
- Flipping pages in `SourcePageViewer.tsx` waits synchronously for the next page's 300 DPI PNG to be lazily rasterized (if first view) and downloaded over the network.
- **Fix:** once the current page image finishes loading (`loadedImageKey === pageKey`), prefetch `pageNumber + 1` in the background using a single `new Image()` (and abort/ignore on rapid flipping) so page turns feel instant.

#### 🟡 P4-5. Inaccurate OCR speed/scope hints & cooperative cancel copy (`P1-4`, `P1-8`)
- `OcrRunnerDrawer.tsx:332` says Re-apply uses `"book rules + global memory"`, whereas the backend strictly applies book-isolated `book_only` rules to guarantee zero cross-book leakage.
- `OcrRunnerDrawer.tsx:350, 391, 408` and `OcrStatusBar.tsx:523` claim Tesseract is `~0.4s/page` and PaddleOCR is `~90s/p`, whereas live Pi 5 runs measure ~4–14 s/page (Tesseract) and ~139 s/page (Paddle).
- `App.tsx:966` says `"Cancelled ..."` immediately on click even though cancellation is cooperative and completes after the current in-flight page finishes (`P1-8`).
- **Fix:** align copy with actual book-isolated semantics, realistic CPU speed ranges, and cooperative cancel timing.

#### 🟡 P4-6. Deployment config (`deploy/raspberry-pi/install.sh`, `telugu-digitizer.service`)
- `install.sh:107–110` sets `OMP_NUM_THREADS=1` globally (needed for Paddle ARM stability), inadvertently throttling Tesseract subprocesses (`P1-3`), and leaves `OCR_PAGE_TIMEOUT_SEC` at the tight 180 s default (`P1-1`).
- **Fix:** configure sensible ARM64 defaults directly in `src/core/config.py` (`ocr_page_timeout_sec=420` on `aarch64`/`arm64`, `tesseract_omp_threads=2`) AND document/emit `TESSERACT_OMP_THREADS=2` and `OCR_PAGE_TIMEOUT_SEC=420` in `deploy/raspberry-pi/install.sh` (keeping `OMP_NUM_THREADS=1` for Paddle safety).

#### ✅ Verified OK in this batch
- `frontend/vite.config.ts` + `SourcePageViewer.tsx` dynamically lazy-load `pdfjs-dist` (`loadPdfJs()`), keeping initial bundle size small.
- `ReviewBlockCard` is wrapped in `React.memo` with a two-density collapsed/expanded layout so long pages render quickly.
- `telugu-digitizer.service` enforces `MemoryHigh=3500M` / `MemoryMax=4500M` + `NoNewPrivileges=true` + `PrivateTmp=true` — well above dual-lane peak RSS (~1.3 GB) while protecting the Pi from OOM lockups.

---

## Batch 5 — Prioritized Fix Matrix & Implementation Tracker

### Priority 1 — Learning & Correction Bugs (Correctness Critical)
| ID | Issue | Implemented Fix | Status |
|---|---|---|---|
| **P3-1** | Editing unrelated word on `auto_applied` line kills valid learned rules (`rejected_count += 1`) | Added `_evaluate_auto_applied_rule_feedback()` per-rule survival check in `src/services/review_service.py` (`submit_block_edit`, `batch_save_and_approve_page`) | ✅ fixed & tested |
| **P3-2** | `harvest_approved_book_corrections()` inflates `approved_count` on repeated calls & double-counts page approvals | Made full-book harvest idempotent via `max(approved_count, len(source_blocks))` + added `skip_block_ids` on single-page approvals (`calibration_service.py`, `review_service.py`) | ✅ fixed & tested |
| **P3-3** | Re-apply never clears stale `auto_applied` edits when rules are disabled/rejected/deleted | Cleared stale human-untouched `auto_applied` blocks back to `raw_text` (`applied_rules=[]`) + refined `auto_applied_flag` (`calibration_service.py`, `review_service.py`) | ✅ fixed & tested |
| **P3-9** | `harvest_approved_book_corrections()` silently resurrected explicitly disabled/rejected rules on next harvest/reapply | Preloaded `status IN ('active', 'disabled', 'rejected')` tombstones in `harvest_approved_book_corrections()` so explicit disables/rejects are respected (`calibration_service.py`) | ✅ fixed & tested |
| **P2-4 / P4-2** | False cross-book conflicts in Correction Memory API & UI | Added scope-isolated `ActiveConflictIndex` in `correction_service.py` and scoped client fallback in `CorrectionMemoryPanel.tsx` | ✅ fixed & tested |
| **P1-6** | Concurrent harvest race can insert duplicate `book_only` rules | Added per-book PostgreSQL `pg_advisory_xact_lock` (`_acquire_book_harvest_lock()`) in `calibration_service.py` | ✅ fixed & tested |
| **P3-5** | `search_corrections()` misses joiner-stripped Telugu lookup | Added `strip_telugu_joiners_for_lookup()` parity in `correction_service.py:search_corrections()` | ✅ fixed & tested |
| **P4-1** | Optimistic `handleSaveBlockEdit` leaves stale `auto_applied_flag` in UI | Cleared `auto_applied_flag: false` & `auto_applied_rules: []` in `frontend/src/App.tsx` | ✅ fixed & built |

### Priority 2 — High-Impact Performance Fixes (Pi 5 & Scaling)
| ID | Issue | Implemented Fix | Status |
|---|---|---|---|
| **P1-5 / P2-1 / P2-3** | O(pages × approved_blocks) DB rebuilds in OCR loop, Re-apply, and `GET /calibration` | Added DB-signature-cached `BookLanguageProfile` + precomputed `BookLearningContext` shared across `OCRJobExecutor.execute_run()`, batched `reapply_calibration_rules_to_unreviewed_pages()` (O(1) SQL), and `get_book_calibration_status()` | ✅ fixed & tested |
| **P2-2 / P3-4** | Training crop capture decodes 25–35 MP PNG once per block + N+1 `TrainingSample` & `CorrectionMemory` queries | Opened page PNG once per page + preloaded `TrainingSample` rows in `review_service.py` and `training_service.py`; batched `CorrectionMemory` feedback updates; switched ZIP SHA-256 to streaming `sha256_file()` | ✅ fixed & tested |
| **P2-5** | Repeated `CorrectionMemory` full scans on page review + double load in `propose_page_autocorrections` | Added signature-cached `get_cached_suggestion_index()` backed by session-detached `CachedCorrectionRule` snapshots in `correction_service.py`, reused in `review_service.py` and `lexicon_service.py` | ✅ fixed & tested |
| **P1-1** | PaddleOCR 180 s page timeout too close to 162.7 s observed max + cold start inside page RPC | Raised Linux ARM64 default `ocr_page_timeout_sec=420` & `ocr_worker_warmup_timeout_sec=240` (`config.py`, `install.sh`), and added dedicated warmup RPC (`{"cmd": "meta", "warmup": True}`) in `paddle_worker.py` | ✅ fixed & tested |
| **P1-2** | Single-lane `OCRJobExecutor` blocks fast Tesseract drafts 16 h behind Paddle | Upgraded `OCRJobExecutor` (`ocr_service.py`) to dual engine lanes (1 Paddle lane + 1 Tesseract lane, each `max_workers=1`) | ✅ fixed & tested |
| **P1-3 / P4-6** | Tesseract forced to 1 thread via global `OMP_NUM_THREADS=1` | Added `tesseract_omp_threads` (default `2`, env `TESSERACT_OMP_THREADS`) passed via `OMP_THREAD_LIMIT` / `OMP_NUM_THREADS` to Tesseract subprocess (`config.py`, `tesseract_provider.py`, `install.sh`) | ✅ fixed & tested |
| **P3-6** | Missing composite PostgreSQL indexes | Added 6 composite indexes in `src/db/models.py` + Alembic migration `alembic/versions/0006_performance_indexes.py` | ✅ fixed & tested |
| **P3-7 / P1-7** | Extra queries in `list_books_with_counts`, missing PDF `304`, dict redundant lookups, duplicated deskew code & re-hashing | Passed `approved_pages_count` into `derive_book_processing_state()`, added weak-ETag-aware `If-None-Match` 304 on `get_book_pdf`/`get_page_image`, cached custom dictionary context & eliminated duplicate `suggest_word`, extracted `_estimate_skew_angle()` & `_fast_file_sha256()` | ✅ fixed & tested |
| **P4-3 / P4-4 / P4-5** | Auto-advance double review fetch, background-tab polling, no next-page image prefetch, inaccurate speed/scope hints | Skipped stale page refresh on auto-advance, added visibility-aware polling backoff (8 s hidden), added next-page image prefetch in `SourcePageViewer.tsx`, updated OCR runner speed/scope/cancel copy | ✅ fixed & tested |

### Verification Run (After Final Edit)
- **Backend (`pytest -v` against PostgreSQL with Alembic `0006_performance_indexes`):** `67 passed, 0 failed, 0 skipped` (includes 7 new targeted tests in `tests/test_performance_and_learning_fixes.py`).
- **Frontend (`npm test -- --run && npm run build`):** `10 test files, 42 passed, 0 failed, 0 skipped` + clean TypeScript check (`tsc --noEmit`) & Vite bundle build.
- **Deployment script syntax:** `bash -n deploy/raspberry-pi/install.sh` exited `0`.

### Deferred / Optional Future Experiments (Not Auto-Changed to Preserve Pinned Models)
- **P1-4:** Benchmarking `cpu_threads=2` or optional `PP-OCRv5_mobile_det` / ONNX Runtime backend on Pi 5 (requires live ARM64 accuracy/stability benchmark; never silently swap pinned model IDs).
- **P2-6:** Periodic orphan cleanup for `training_crops/` on rare rolled-back transactions.
- **P3-8:** Lexicon `delete1_index` RAM tuning (currently comfortable within 8 GB Pi 5 memory budget).
