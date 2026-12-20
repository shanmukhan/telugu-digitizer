import { useEffect, useId, useRef } from "react";
import type {
  BookCalibrationStatus,
  BookOCRRunSummary,
  BookSummary,
  HostCapabilities,
} from "../types/api";
import { computeBookOcrCoverage, formatEngineLabel } from "../utils/formatters";
import { CalibrationSetupPanel } from "./CalibrationSetupPanel";

interface OcrRunnerDrawerProps {
  open: boolean;
  book: BookSummary;
  runs: BookOCRRunSummary[];
  calibration?: BookCalibrationStatus | null;
  capabilities: HostCapabilities | null;
  isOcrRunning: boolean;
  usePaddle: boolean;
  useTesseract: boolean;
  ocrStartPage: string;
  ocrEndPage: string;
  ocrPreprocessing: "none" | "deskew" | "contrast_clahe" | "textured_bold";
  ocrRenderDpi: number;
  ocrForceRerun: boolean;
  ocrIncludeDigital: boolean;
  onUsePaddleChange: (v: boolean) => void;
  onUseTesseractChange: (v: boolean) => void;
  onStartPageChange: (v: string) => void;
  onEndPageChange: (v: string) => void;
  onPreprocessingChange: (v: "none" | "deskew" | "contrast_clahe" | "textured_bold") => void;
  onRenderDpiChange: (v: number) => void;
  onForceRerunChange: (v: boolean) => void;
  onIncludeDigitalChange: (v: boolean) => void;
  onStartOcr: (preset?: "sample_5" | "full" | "quick_tesseract" | "remaining") => Promise<void>;
  onStartCalibration?: (config: {
    startPage: number;
    calibrationPageCount: number;
    endPage: number;
  }) => Promise<void>;
  onProcessRemainingWithCalibration?: (quickTesseract?: boolean) => Promise<void>;
  onReapplyCalibrationRules?: () => Promise<void>;
  onResumeRun: (runId: string) => Promise<void>;
  onCancelRun: (runId: string) => Promise<void>;
  onClose: () => void;
}

export function OcrRunnerDrawer({
  open,
  book,
  runs,
  calibration,
  capabilities,
  isOcrRunning,
  usePaddle,
  useTesseract,
  ocrStartPage,
  ocrEndPage,
  ocrPreprocessing,
  ocrRenderDpi,
  ocrForceRerun,
  ocrIncludeDigital,
  onUsePaddleChange,
  onUseTesseractChange,
  onStartPageChange,
  onEndPageChange,
  onPreprocessingChange,
  onRenderDpiChange,
  onForceRerunChange,
  onIncludeDigitalChange,
  onStartOcr,
  onStartCalibration,
  onProcessRemainingWithCalibration,
  onReapplyCalibrationRules,
  onResumeRun,
  onCancelRun,
  onClose,
}: OcrRunnerDrawerProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const titleId = useId();

  const paddleAvailable = capabilities?.engines.paddle_ppocrv5_te?.available !== false;
  const tesseractAvailable = capabilities?.engines.tesseract_tel_best?.available !== false;

  const activeRuns = runs.filter((r) => r.status === "running" || r.status === "queued");
  const resumableRuns = runs.filter((r) => r.status === "partial" || r.status === "failed");
  const completedRuns = runs.filter((r) => r.status === "completed");
  const coverage = computeBookOcrCoverage(book, runs);
  const effectiveRemStart =
    calibration?.remaining_start_page != null
      ? Math.max(coverage.nextStartPage, calibration.remaining_start_page)
      : coverage.nextStartPage;
  const effectiveRemEnd = calibration?.remaining_end_page ?? coverage.nextEndPage;
  const effectiveRemCount =
    effectiveRemEnd >= effectiveRemStart
      ? Math.min(coverage.remainingPagesCount, effectiveRemEnd - effectiveRemStart + 1)
      : 0;
  const nextBatchStart = coverage.isPartialCoverage
    ? effectiveRemStart
    : (calibration?.calibration_start_page ?? book.calibration_start_page ?? 1);
  const nextBatchCount = Math.min(
    calibration?.calibration_page_count ?? book.calibration_page_count ?? 5,
    Math.max(1, book.page_count - nextBatchStart + 1),
  );
  const nextBatchEnd = Math.min(book.page_count, nextBatchStart + nextBatchCount - 1);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open && !dialog.open) {
      if (typeof dialog.showModal === "function") {
        dialog.showModal();
      } else {
        dialog.setAttribute("open", "");
      }
    } else if (!open && dialog.open) {
      dialog.close();
    }
  }, [open]);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog || "closedBy" in HTMLDialogElement.prototype) return;
    const outside = (e: PointerEvent) => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    let pressedOutside = false;
    const onDown = (e: PointerEvent) => {
      pressedOutside = outside(e);
    };
    const onUp = (e: PointerEvent) => {
      if (pressedOutside && outside(e)) dialog.close();
    };
    dialog.addEventListener("pointerdown", onDown);
    dialog.addEventListener("pointerup", onUp);
    return () => {
      dialog.removeEventListener("pointerdown", onDown);
      dialog.removeEventListener("pointerup", onUp);
    };
  }, []);

  return (
    <dialog
      ref={dialogRef}
      className="drawer-dialog ocr-drawer"
      {...({ closedby: "any" } as Record<string, unknown>)}
      aria-labelledby={titleId}
      onClose={() => {
        const d = dialogRef.current;
        if (d) d.returnValue = "";
        onClose();
      }}
    >
      <div className="drawer-head">
        <div>
          <h1 id={titleId}>OCR Engines &amp; Runs</h1>
          <p className="hint-text" style={{ margin: "0.15rem 0 0" }}>
            <span lang="te">{book.title}</span> · {book.scanned_pages_count + book.mixed_pages_count} scanned ·{" "}
            {book.digital_text_pages_count} digital
          </p>
        </div>
        <form method="dialog">
          <button type="submit" value="close" className="btn-compact" aria-label="Close OCR panel" autoFocus>
            ✕
          </button>
        </form>
      </div>

      <div className="drawer-body">
        {activeRuns.length > 0 && (
          <section className="drawer-section" aria-label="Active OCR runs">
            <h2 className="drawer-section-title">Running / Queued</h2>
            <ul className="drawer-run-list">
              {activeRuns.map((run) => (
                <li key={run.ocr_run_id} className="drawer-run-item active">
                  <div>
                    <strong>{formatEngineLabel(run.engine)}</strong>
                    <div className="hint-text">
                      {run.status === "running"
                        ? `${run.progress_current ?? 0} / ${run.progress_total ?? book.scanned_pages_count} pages`
                        : "Queued"}
                    </div>
                  </div>
                  <button
                    type="button"
                    className="danger btn-compact"
                    onClick={() => void onCancelRun(run.ocr_run_id)}
                  >
                    Cancel
                  </button>
                </li>
              ))}
            </ul>
          </section>
        )}

        {resumableRuns.length > 0 && (
          <section className="drawer-section" aria-label="Paused OCR runs">
            <h2 className="drawer-section-title">Resume Paused / Partial Runs</h2>
            <ul className="drawer-run-list">
              {resumableRuns.map((run) => (
                <li key={run.ocr_run_id} className="drawer-run-item warn">
                  <div>
                    <strong>{formatEngineLabel(run.engine)}</strong>
                    <div className="hint-text">
                      {run.progress_current ?? 0} / {run.progress_total || book.scanned_pages_count} pages saved
                    </div>
                  </div>
                  <button
                    type="button"
                    className="primary btn-compact"
                    disabled={isOcrRunning}
                    onClick={async () => {
                      await onResumeRun(run.ocr_run_id);
                      onClose();
                    }}
                  >
                    Resume
                  </button>
                </li>
              ))}
            </ul>
          </section>
        )}

        {coverage.isPartialCoverage && effectiveRemCount > 0 && (
          <section className="drawer-section drawer-section-highlight" aria-label="Continue OCR">
            <h2 className="drawer-section-title">Continue OCR on Remaining Pages</h2>
            <div className="badge-row" style={{ marginBottom: "0.4rem" }}>
              <span className="pill-tag info">
                ✓ Pages {coverage.coveredRangeLabel} OCR&apos;d ({coverage.coveredPagesCount}/{coverage.totalPages})
              </span>
              <span className="metric-chip">
                <strong>{effectiveRemCount}</strong> remaining (PDF {effectiveRemStart}–{effectiveRemEnd})
              </span>
            </div>
            <p className="hint-text" style={{ margin: "0 0 0.75rem" }}>
              Ready to process the rest of the book? Continue with your selected engines — your approved edits on Pages {coverage.coveredRangeLabel} are preserved.
            </p>
            <div className="badge-row">
              {calibration &&
              calibration.calibration_start_page !== null &&
              onProcessRemainingWithCalibration ? (
                <button
                  type="button"
                  className="primary"
                  disabled={isOcrRunning || (!usePaddle && !useTesseract)}
                  onClick={async () => {
                    await onProcessRemainingWithCalibration(false);
                    onClose();
                  }}
                >
                  ✨ Apply Calibration &amp; Continue (PDF {effectiveRemStart}–{effectiveRemEnd})
                </button>
              ) : (
                <button
                  type="button"
                  className="primary"
                  disabled={isOcrRunning || (!usePaddle && !useTesseract)}
                  onClick={async () => {
                    await onStartOcr("remaining");
                    onClose();
                  }}
                >
                  ▶ Continue Remaining Pages ({effectiveRemStart}–{effectiveRemEnd})
                </button>
              )}
              {tesseractAvailable && (
                <button
                  type="button"
                  disabled={isOcrRunning}
                  onClick={async () => {
                    if (
                      calibration &&
                      calibration.calibration_start_page !== null &&
                      onProcessRemainingWithCalibration
                    ) {
                      await onProcessRemainingWithCalibration(true);
                    } else {
                      await onStartOcr("quick_tesseract");
                    }
                    onClose();
                  }}
                >
                  ⚡ Fast Draft Remaining ({effectiveRemStart}–{effectiveRemEnd})
                </button>
              )}
              {onReapplyCalibrationRules && completedRuns.length > 0 && (
                <button
                  type="button"
                  className="btn-compact"
                  disabled={isOcrRunning}
                  title="Apply newly discovered word-level rules across already-OCR'd unreviewed pages"
                  onClick={async () => {
                    await onReapplyCalibrationRules();
                    onClose();
                  }}
                >
                  ✨ Re-apply Rules ({calibration?.learned_word_rules_count ?? 0})
                </button>
              )}
            </div>
          </section>
        )}

        {onStartCalibration && (
          <section className="drawer-section" aria-label="Calibration batch setup">
            {coverage.isPartialCoverage ? (
              <details className="drawer-collapsible">
                <summary>
                  <span>
                    🎯 Calibrate Additional Batch (Next: PDF {nextBatchStart}–{nextBatchEnd})
                  </span>
                  <span className="hint-text">Expand</span>
                </summary>
                <CalibrationSetupPanel
                  book={book}
                  compact
                  disabled={isOcrRunning || (!usePaddle && !useTesseract)}
                  coveredRangeLabel={coverage.coveredRangeLabel}
                  nextUncoveredPage={effectiveRemStart}
                  initialStartPage={nextBatchStart}
                  initialCalibrationPages={nextBatchCount}
                  initialEndPage={calibration?.book_end_page ?? book.calibration_end_page ?? book.page_count}
                  onStartCalibration={async (cfg) => {
                    await onStartCalibration(cfg);
                    onClose();
                  }}
                />
              </details>
            ) : (
              <CalibrationSetupPanel
                book={book}
                compact
                disabled={isOcrRunning || (!usePaddle && !useTesseract)}
                coveredRangeLabel={coverage.coveredRangeLabel}
                nextUncoveredPage={null}
                initialStartPage={nextBatchStart}
                initialCalibrationPages={nextBatchCount}
                initialEndPage={calibration?.book_end_page ?? book.calibration_end_page ?? book.page_count}
                onStartCalibration={async (cfg) => {
                  await onStartCalibration(cfg);
                  onClose();
                }}
              />
            )}
          </section>
        )}

        {(!coverage.isPartialCoverage ||
          (!coverage.hasAnyOcr && (paddleAvailable || tesseractAvailable))) && (
          <section className="drawer-section" aria-label="Quick OCR presets">
            <h2 className="drawer-section-title">Quick Presets</h2>
            <div className="preset-grid">
              {!coverage.isPartialCoverage &&
                onReapplyCalibrationRules &&
                completedRuns.length > 0 && (
                  <button
                    type="button"
                    className="preset-card"
                    disabled={isOcrRunning}
                    onClick={async () => {
                      await onReapplyCalibrationRules();
                      onClose();
                    }}
                  >
                    <strong>✨ Re-apply Learned Rules to Unreviewed Pages</strong>
                    <span className="hint-text">
                      Apply newly discovered book-isolated word &amp; pattern rules (
                      {calibration?.learned_word_rules_count ?? 0} book rule(s)) across
                      already-OCR&apos;d unreviewed pages. Approved pages, manual edits, and raw OCR
                      are never overwritten.
                    </span>
                  </button>
                )}

              {!coverage.isPartialCoverage && (
                <button
                  type="button"
                  className="preset-card"
                  disabled={isOcrRunning || !tesseractAvailable}
                  onClick={async () => {
                    await onStartOcr("quick_tesseract");
                    onClose();
                  }}
                >
                  <strong>⚡ Quick Full-Book Draft</strong>
                  <span className="hint-text">
                    Tesseract 5 Telugu (fast CPU draft · ~3–15s/page) across all {book.page_count} pages for quick
                    proofreading.
                  </span>
                </button>
              )}

              {!coverage.hasAnyOcr && (
                <button
                  type="button"
                  className="preset-card"
                  disabled={isOcrRunning || (!paddleAvailable && !tesseractAvailable)}
                  onClick={async () => {
                    await onStartOcr("sample_5");
                    onClose();
                  }}
                >
                  <strong>🔎 5-Page Accuracy Test</strong>
                  <span className="hint-text">
                    Run selected engines on Pages 1–{Math.min(5, book.page_count)} to preview Telugu
                    accuracy first.
                  </span>
                </button>
              )}
            </div>
          </section>
        )}

        <section className="drawer-section" aria-label="Custom OCR configuration">
          <h2 className="drawer-section-title">Custom Run Configuration</h2>

          <fieldset className="sidebar-fieldset">
            <legend className="hint-text">Engines</legend>
            <div className="checkbox-row">
              <input
                id="drawer-eng-paddle"
                type="checkbox"
                checked={usePaddle}
                disabled={!paddleAvailable}
                onChange={(e) => onUsePaddleChange(e.target.checked)}
              />
              <label htmlFor="drawer-eng-paddle">
                PaddleOCR PP-OCRv5{" "}
                <span className="hint-text">
                  {!paddleAvailable
                    ? `(${capabilities?.engines.paddle_ppocrv5_te?.reason ?? "Unavailable"})`
                    : "(high accuracy · ~1–2.5 min/p on Pi CPU)"}
                </span>
              </label>
            </div>
            <div className="checkbox-row">
              <input
                id="drawer-eng-tess"
                type="checkbox"
                checked={useTesseract}
                disabled={!tesseractAvailable}
                onChange={(e) => onUseTesseractChange(e.target.checked)}
              />
              <label htmlFor="drawer-eng-tess">
                Tesseract 5 Telugu{" "}
                <span className="hint-text">
                  {!tesseractAvailable
                    ? `(${capabilities?.engines.tesseract_tel_best?.reason ?? "Unavailable"})`
                    : "(fast draft · runs in parallel with Paddle)"}
                </span>
              </label>
            </div>
          </fieldset>

          <fieldset className="sidebar-fieldset">
            <legend className="hint-text">Page Range</legend>
            <div className="range-grid">
              <label className="hint-text" htmlFor="drawer-ocr-start">
                Start page
                <input
                  id="drawer-ocr-start"
                  type="number"
                  className="compact-number-input"
                  min={1}
                  max={book.page_count}
                  value={ocrStartPage}
                  onChange={(e) => onStartPageChange(e.target.value)}
                />
              </label>
              <label className="hint-text" htmlFor="drawer-ocr-end">
                End page
                <input
                  id="drawer-ocr-end"
                  type="number"
                  className="compact-number-input"
                  min={1}
                  max={book.page_count}
                  value={ocrEndPage}
                  placeholder={String(book.page_count)}
                  onChange={(e) => onEndPageChange(e.target.value)}
                />
              </label>
            </div>
            <div className="badge-row" style={{ marginTop: "0.45rem" }}>
              {coverage.isPartialCoverage && (
                <button
                  type="button"
                  className="btn-compact"
                  onClick={() => {
                    onStartPageChange(String(coverage.nextStartPage));
                    onEndPageChange(String(coverage.nextEndPage));
                  }}
                >
                  Remaining ({coverage.nextStartPage}–{coverage.nextEndPage})
                </button>
              )}
              <button
                type="button"
                className="btn-compact"
                onClick={() => {
                  onStartPageChange("1");
                  onEndPageChange(String(Math.min(5, book.page_count)));
                }}
              >
                Pages 1–5
              </button>
              <button
                type="button"
                className="btn-compact"
                onClick={() => {
                  onStartPageChange("1");
                  onEndPageChange(String(book.page_count));
                }}
              >
                All ({book.page_count})
              </button>
            </div>
          </fieldset>

          <details className="drawer-advanced">
            <summary className="hint-text">Advanced Preprocessing &amp; DPI</summary>
            <div className="drawer-advanced-body">
              <label className="form-field">
                <span>Scan Preprocessing</span>
                <select
                  aria-label="OCR preprocessing profile"
                  value={ocrPreprocessing}
                  onChange={(e) =>
                    onPreprocessingChange(
                      e.target.value as "none" | "deskew" | "contrast_clahe" | "textured_bold",
                    )
                  }
                >
                  <option value="none">None (Raw 300 DPI scan)</option>
                  <option value="deskew">Auto-Deskew + Contrast</option>
                  <option value="contrast_clahe">CLAHE Adaptive Contrast + Denoise</option>
                  <option value="textured_bold">Textured / Bold Headings (Deskew + Solidify Ink)</option>
                </select>
              </label>
              <label className="form-field">
                <span>Render Resolution</span>
                <select
                  aria-label="OCR render DPI"
                  value={ocrRenderDpi}
                  onChange={(e) => onRenderDpiChange(Number(e.target.value))}
                >
                  <option value={300}>300 DPI (Standard)</option>
                  <option value={400}>400 DPI (Fine / Faded print)</option>
                </select>
              </label>
              <div className="checkbox-row">
                <input
                  id="drawer-force-rerun"
                  type="checkbox"
                  checked={ocrForceRerun}
                  onChange={(e) => onForceRerunChange(e.target.checked)}
                />
                <label htmlFor="drawer-force-rerun">Force fresh OCR re-run</label>
              </div>
              <div className="checkbox-row">
                <input
                  id="drawer-include-digital"
                  type="checkbox"
                  checked={ocrIncludeDigital}
                  onChange={(e) => onIncludeDigitalChange(e.target.checked)}
                />
                <label htmlFor="drawer-include-digital">Include digital-text pages in visual OCR</label>
              </div>
            </div>
          </details>

          <button
            type="button"
            className="primary drawer-submit-btn"
            disabled={isOcrRunning || (!usePaddle && !useTesseract)}
            onClick={async () => {
              await onStartOcr();
              onClose();
            }}
          >
            {isOcrRunning ? "OCR In Progress…" : "Run Selected OCR"}
          </button>
        </section>

        {completedRuns.length > 0 && (
          <section className="drawer-section" aria-label="Completed OCR runs">
            <h2 className="drawer-section-title">Completed Runs ({completedRuns.length})</h2>
            <ul className="drawer-run-list">
              {completedRuns.map((run) => (
                <li key={run.ocr_run_id} className="drawer-run-item">
                  <div>
                    <strong>{formatEngineLabel(run.engine)}</strong>
                    <div className="hint-text">
                      {run.progress_current ?? book.scanned_pages_count} pages ·{" "}
                      <span title={run.model_id ?? undefined}>{run.model_id ?? "default"}</span>
                    </div>
                  </div>
                  <span className="badge ok">✓ Ready</span>
                </li>
              ))}
            </ul>
          </section>
        )}
      </div>
    </dialog>
  );
}
