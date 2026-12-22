import { useEffect, useState } from "react";
import type {
  BookCalibrationStatus,
  HostCapabilities,
  PageReviewPayload,
} from "../types/api";
import { formatEngineLabel } from "../utils/formatters";
import { HelpTip } from "./HelpTip";

export interface ReprocessPageOptions {
  engine: string;
  renderDpi: number;
  preprocessingProfile: "none" | "deskew" | "contrast_clahe" | "textured_bold";
  tesseractPsm: number;
  applyBookRules: boolean;
  useBookVocabContext: boolean;
  applyCharPatterns: boolean;
}

interface ReprocessPageDialogProps {
  open: boolean;
  review: PageReviewPayload;
  calibration: BookCalibrationStatus | null;
  capabilities: HostCapabilities | null;
  busy: boolean;
  onClose: () => void;
  onSubmit: (options: ReprocessPageOptions) => Promise<void>;
}

export function ReprocessPageDialog({
  open,
  review,
  calibration,
  capabilities,
  busy,
  onClose,
  onSubmit,
}: ReprocessPageDialogProps) {
  const paddleAvailable = capabilities?.engines.paddle_ppocrv5_te?.available ?? true;
  const tessAvailable = capabilities?.engines.tesseract_tel_best?.available ?? true;

  const defaultEngine =
    review.primary_engine === "tesseract" && tessAvailable
      ? "tesseract_tel_best"
      : paddleAvailable
        ? "paddle_ppocrv5_te"
        : "tesseract_tel_best";

  const [engine, setEngine] = useState<string>(defaultEngine);
  const [renderDpi, setRenderDpi] = useState<number>(review.render_dpi ?? 300);
  const [preprocessingProfile, setPreprocessingProfile] = useState<
    "none" | "deskew" | "contrast_clahe" | "textured_bold"
  >("none");
  const [applyBookRules, setApplyBookRules] = useState(true);
  const [useBookVocabContext, setUseBookVocabContext] = useState(true);
  const [applyCharPatterns, setApplyCharPatterns] = useState(true);

  useEffect(() => {
    if (!open) return;
    setEngine(defaultEngine);
    setRenderDpi(review.render_dpi ?? 300);
    setApplyBookRules(true);
    setUseBookVocabContext(true);
    setApplyCharPatterns(true);
  }, [open, defaultEngine, review.render_dpi]);

  useEffect(() => {
    if (!open) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape" && !busy) onClose();
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [open, busy, onClose]);

  if (!open) return null;

  const approvedRefPages = calibration?.approved_reference_pages_count ?? 0;
  const activeBookRules = calibration?.learned_word_rules_count ?? 0;
  const vocabSize = calibration?.book_vocab_size ?? 0;
  const charPatternsCount = calibration?.learned_char_patterns?.length ?? 0;
  const hasManualEdits = review.blocks.some((b) => b.is_edited);

  return (
    <div
      className="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="reprocess-dialog-title"
      onClick={(e) => {
        if (e.target === e.currentTarget && !busy) onClose();
      }}
    >
      <div className="modal-dialog" style={{ inlineSize: "min(560px, 94vw)" }}>
        <div className="modal-header">
          <div>
            <h2 id="reprocess-dialog-title" style={{ margin: 0 }}>
              Reprocess OCR — Page {review.page_number}
            </h2>
            <p className="hint-text" style={{ margin: "0.2rem 0 0" }}>
              Runs OCR on Page {review.page_number} only as a reviewable candidate.
            </p>
          </div>
          <button type="button" className="btn-compact" disabled={busy} onClick={onClose}>
            ✕
          </button>
        </div>

        <form
          className="modal-body"
          style={{ display: "flex", flexDirection: "column", gap: "0.85rem" }}
          onSubmit={(e) => {
            e.preventDefault();
            void onSubmit({
              engine,
              renderDpi,
              preprocessingProfile,
              tesseractPsm: 6,
              applyBookRules,
              useBookVocabContext,
              applyCharPatterns,
            });
          }}
        >
          {(review.review_status === "approved" || hasManualEdits) && (
            <div className="reprocess-banner warn" style={{ marginBottom: 0 }}>
              <strong>Existing work is protected:</strong> Page {review.page_number} currently has{" "}
              {review.review_status === "approved" ? "Approved status" : "manual edits"}. Reprocessing
              creates a separate candidate so you can compare before deciding whether to accept or
              reject it.
            </div>
          )}

          <div style={{ display: "grid", gridTemplateColumns: "1fr 120px", gap: "0.6rem" }}>
            <label className="hint-text">
              OCR Engine
              <select
                aria-label="OCR engine for reprocessing"
                value={engine}
                onChange={(e) => setEngine(e.target.value)}
                style={{ width: "100%", marginTop: "0.25rem" }}
              >
                <option value="paddle_ppocrv5_te" disabled={!paddleAvailable}>
                  {formatEngineLabel("paddle_ppocrv5_te")}
                  {!paddleAvailable ? " (Unavailable on this host)" : ""}
                </option>
                <option value="tesseract_tel_best" disabled={!tessAvailable}>
                  {formatEngineLabel("tesseract_tel_best")}
                  {!tessAvailable ? " (Unavailable on this host)" : ""}
                </option>
              </select>
            </label>

            <label className="hint-text">
              Scan DPI
              <select
                aria-label="Render DPI for reprocessing"
                value={renderDpi}
                onChange={(e) => setRenderDpi(Number(e.target.value))}
                style={{ width: "100%", marginTop: "0.25rem" }}
              >
                <option value={200}>200 DPI</option>
                <option value={300}>300 DPI</option>
                <option value={400}>400 DPI</option>
              </select>
            </label>
          </div>

          <label className="hint-text">
            Image Preprocessing
            <select
              aria-label="Image preprocessing profile"
              value={preprocessingProfile}
              onChange={(e) =>
                setPreprocessingProfile(
                  e.target.value as "none" | "deskew" | "contrast_clahe" | "textured_bold",
                )
              }
              style={{ width: "100%", marginTop: "0.25rem" }}
            >
              <option value="none">None (Original Scan)</option>
              <option value="deskew">Auto-Deskew</option>
              <option value="contrast_clahe">Contrast Enhancement (CLAHE)</option>
              <option value="textured_bold">Textured / Bold Heading Cleanup</option>
            </select>
          </label>

          <fieldset
            style={{
              border: "1px solid var(--border)",
              borderRadius: "0.55rem",
              padding: "0.7rem 0.8rem",
              display: "flex",
              flexDirection: "column",
              gap: "0.5rem",
            }}
          >
            <legend style={{ fontWeight: 650, fontSize: "0.86rem", paddingInline: "0.3rem" }}>
              Book-Specific Learning Options{" "}
              <HelpTip
                title="How Book-Specific Learning Works"
                description="Uses your previously approved pages and book-only rules during post-OCR contextual correction. Neural OCR model weights are pinned and are not fine-tuned live."
              />
            </legend>

            <label className="inline-check-label">
              <input
                type="checkbox"
                checked={applyBookRules}
                onChange={(e) => setApplyBookRules(e.target.checked)}
              />
              <span>
                Use book-specific approved corrections &amp; spelling rules (
                <strong>{activeBookRules}</strong> active rules from{" "}
                <strong>{approvedRefPages}</strong> approved reference pages)
              </span>
            </label>

            <label className="inline-check-label">
              <input
                type="checkbox"
                checked={useBookVocabContext}
                onChange={(e) => setUseBookVocabContext(e.target.checked)}
              />
              <span>
                Use book-specific verified vocabulary &amp; surrounding-word context (
                <strong>{vocabSize}</strong> verified words)
              </span>
            </label>

            <label className="inline-check-label">
              <input
                type="checkbox"
                checked={applyCharPatterns}
                onChange={(e) => setApplyCharPatterns(e.target.checked)}
              />
              <span>
                Apply recurring book character/diacritic confusion patterns (
                <strong>{charPatternsCount}</strong> patterns)
              </span>
            </label>

            <p className="hint-text" style={{ margin: "0.2rem 0 0" }}>
              Note: Learning applies retrieval-assisted book rules and context bigrams after OCR
              recognition; original raw OCR output is always retained separately.
            </p>
          </fieldset>

          <div className="modal-footer" style={{ padding: 0, borderTop: "none" }}>
            <button type="button" disabled={busy} onClick={onClose}>
              Cancel
            </button>
            <button type="submit" className="primary" disabled={busy}>
              {busy ? "Starting Reprocess…" : `Run OCR on Page ${review.page_number}`}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
