import { useEffect, useRef, useState } from "react";
import type { HostCapabilities } from "../types/api";
import { formatEngineLabel } from "../utils/formatters";

export type PostCreateAction = "calibrate_5" | "full_ocr" | "later";

export interface NewBookProcessingPlan {
  action: PostCreateAction;
  engines: string[];
  renderDpi: number;
  calibrationStartPage: number;
  calibrationPageCount: number;
}

interface NewBookWizardDialogProps {
  open: boolean;
  busy: boolean;
  capabilities: HostCapabilities | null;
  onClose: () => void;
  onCreateBook: (formData: FormData, plan: NewBookProcessingPlan) => Promise<void>;
}

const SUBJECT_PRESETS = [
  "Literature / Novel",
  "Poetry / Padyalu",
  "History / Biography",
  "Philosophy / Spiritual",
  "Academic / Reference",
  "Short Stories",
];

function stripPdfExtension(filename: string): string {
  return filename.replace(/\.pdf$/i, "").replace(/[_-]+/g, " ").trim();
}

export function NewBookWizardDialog({
  open,
  busy,
  capabilities,
  onClose,
  onCreateBook,
}: NewBookWizardDialogProps) {
  const paddleAvailable = capabilities?.engines.paddle_ppocrv5_te?.available ?? true;
  const tessAvailable = capabilities?.engines.tesseract_tel_best?.available ?? true;
  const maxUploadMb = capabilities?.max_upload_mb ?? 150;
  const maxPdfPages = capabilities?.max_pdf_pages ?? 1200;

  const [step, setStep] = useState<1 | 2 | 3 | 4>(1);
  const [dragging, setDragging] = useState(false);
  const [file, setFile] = useState<File | null>(null);
  const [fileError, setFileError] = useState<string | null>(null);
  const [detectedPageCount, setDetectedPageCount] = useState<number | null>(null);
  const [previewDataUrl, setPreviewDataUrl] = useState<string | null>(null);
  const [inspectingPdf, setInspectingPdf] = useState(false);

  // Step 2: Book metadata
  const [title, setTitle] = useState("");
  const [author, setAuthor] = useState("");
  const [languageCode, setLanguageCode] = useState("te");
  const [subject, setSubject] = useState("");
  const [publicationYear, setPublicationYear] = useState("");
  const [description, setDescription] = useState("");
  const [orthographyProfile, setOrthographyProfile] = useState("unspecified");
  const [trainingConsent, setTrainingConsent] = useState(false);

  // Step 3: Processing preferences
  const [postAction, setPostAction] = useState<PostCreateAction>("calibrate_5");
  const [usePaddle, setUsePaddle] = useState(paddleAvailable);
  const [useTesseract, setUseTesseract] = useState(tessAvailable);
  const [renderDpi, setRenderDpi] = useState(300);
  const [calibrationStartPage, setCalibrationStartPage] = useState(1);
  const [calibrationPageCount, setCalibrationPageCount] = useState(5);

  const fileInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!open) return;
    setStep(1);
    setFile(null);
    setFileError(null);
    setDetectedPageCount(null);
    setPreviewDataUrl(null);
    setTitle("");
    setAuthor("");
    setLanguageCode("te");
    setSubject("");
    setPublicationYear("");
    setDescription("");
    setOrthographyProfile("unspecified");
    setTrainingConsent(false);
    setPostAction("calibrate_5");
    setUsePaddle(paddleAvailable);
    setUseTesseract(tessAvailable);
    setRenderDpi(300);
    setCalibrationStartPage(1);
    setCalibrationPageCount(5);
  }, [open, paddleAvailable, tessAvailable]);

  useEffect(() => {
    if (!open) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape" && !busy) onClose();
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [open, busy, onClose]);

  if (!open) return null;

  async function inspectSelectedFile(candidate: File | null) {
    setFileError(null);
    setDetectedPageCount(null);
    setPreviewDataUrl(null);

    if (!candidate) {
      setFile(null);
      return;
    }

    if (!candidate.name.toLowerCase().endsWith(".pdf") && candidate.type !== "application/pdf") {
      setFileError("Please select a valid PDF file (.pdf).");
      setFile(null);
      return;
    }

    const sizeMb = candidate.size / (1024 * 1024);
    if (sizeMb > maxUploadMb) {
      setFileError(`PDF is ${sizeMb.toFixed(1)} MB, which exceeds the ${maxUploadMb} MB limit.`);
      setFile(null);
      return;
    }

    // Quick %PDF- header check where supported
    if (typeof candidate.slice === "function" && typeof candidate.slice(0, 5).text === "function") {
      try {
        const header = await candidate.slice(0, 5).text();
        if (header && !header.startsWith("%PDF-")) {
          setFileError("Selected file does not have a valid %PDF- header.");
          setFile(null);
          return;
        }
      } catch {
        // Ignore in limited test environments.
      }
    }

    setFile(candidate);
    if (!title.trim()) {
      setTitle(stripPdfExtension(candidate.name));
    }

    // Best-effort client-side PDF.js page count & page-1 thumbnail preview
    if (typeof candidate.arrayBuffer === "function" && typeof document !== "undefined") {
      setInspectingPdf(true);
      try {
        const [pdfjs, workerUrlMod] = await Promise.all([
          import("pdfjs-dist"),
          import("pdfjs-dist/build/pdf.worker.min.mjs?url"),
        ]);
        pdfjs.GlobalWorkerOptions.workerSrc = workerUrlMod.default;
        const buf = await candidate.arrayBuffer();
        const doc = await pdfjs.getDocument({ data: new Uint8Array(buf) }).promise;
        const numPages = doc.numPages;
        setDetectedPageCount(numPages);
        if (numPages > maxPdfPages) {
          setFileError(`PDF has ${numPages} pages, exceeding the ${maxPdfPages}-page limit.`);
        }
        try {
          const p1 = await doc.getPage(1);
          const vp = p1.getViewport({ scale: 0.35 });
          const canvas = document.createElement("canvas");
          canvas.width = Math.max(1, Math.floor(vp.width));
          canvas.height = Math.max(1, Math.floor(vp.height));
          const ctx = canvas.getContext("2d");
          if (ctx) {
            await p1.render({ canvasContext: ctx, viewport: vp }).promise;
            setPreviewDataUrl(canvas.toDataURL("image/png"));
          }
        } catch {
          // Canvas preview unavailable in headless/jsdom environments.
        }
        await doc.destroy().catch(() => {});
      } catch {
        // Fallback smoothly: server-side import validates and extracts page count accurately.
      } finally {
        setInspectingPdf(false);
      }
    }
  }

  async function handleFinishCreate() {
    if (!file || !title.trim()) return;
    const formData = new FormData();
    formData.append("file", file);
    formData.append("title", title.trim());
    if (author.trim()) formData.append("author", author.trim());
    if (subject.trim()) formData.append("subject", subject.trim());
    if (description.trim()) formData.append("description", description.trim());
    if (publicationYear.trim()) {
      const parsedYr = Number(publicationYear.trim());
      if (Number.isInteger(parsedYr) && parsedYr > 0) {
        formData.append("publication_year", String(parsedYr));
      }
    }
    formData.append("language_code", languageCode);
    formData.append("orthography_profile", orthographyProfile);
    formData.append("training_consent", String(trainingConsent));

    const engines: string[] = [];
    if (usePaddle && paddleAvailable) engines.push("paddle_ppocrv5_te");
    if (useTesseract && tessAvailable) engines.push("tesseract_tel_best");
    if (engines.length === 0) {
      engines.push(paddleAvailable ? "paddle_ppocrv5_te" : "tesseract_tel_best");
    }

    await onCreateBook(formData, {
      action: postAction,
      engines,
      renderDpi,
      calibrationStartPage: Math.max(1, calibrationStartPage),
      calibrationPageCount: Math.max(1, calibrationPageCount),
    });
  }

  const canProceedStep1 = Boolean(file && !fileError);
  const canProceedStep2 = Boolean(title.trim());

  return (
    <div
      className="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="new-book-wizard-title"
      onClick={(e) => {
        if (e.target === e.currentTarget && !busy) onClose();
      }}
    >
      <div className="modal-dialog" style={{ inlineSize: "min(660px, 95vw)" }}>
        <div className="modal-header">
          <div>
            <h2 id="new-book-wizard-title" style={{ margin: 0 }}>
              New Book Wizard
            </h2>
            <p className="hint-text" style={{ margin: "0.2rem 0 0" }}>
              Every book stays isolated with its own scans, OCR runs, reference library, and book memory.
            </p>
          </div>
          <button type="button" className="btn-compact" disabled={busy} onClick={onClose}>
            ✕
          </button>
        </div>

        <div className="modal-body">
          <div className="wizard-steps-bar" aria-label="Book creation steps">
            {[
              [1, "1. Upload PDF"],
              [2, "2. Book Details"],
              [3, "3. OCR Defaults"],
              [4, "4. Create & Start"],
            ].map(([idx, label]) => {
              const num = idx as number;
              const cls = step === num ? "active" : step > num ? "done" : "";
              return (
                <div key={num} className={`wizard-step-pill ${cls}`.trim()}>
                  {step > num ? "✓ " : ""}
                  {label}
                </div>
              );
            })}
          </div>

          {step === 1 && (
            <div style={{ display: "flex", flexDirection: "column", gap: "0.75rem" }}>
              <div
                className={`dropzone-box ${dragging ? "dragging" : ""}`.trim()}
                onDragOver={(e) => {
                  e.preventDefault();
                  setDragging(true);
                }}
                onDragLeave={() => setDragging(false)}
                onDrop={(e) => {
                  e.preventDefault();
                  setDragging(false);
                  const dropped = e.dataTransfer.files?.[0] ?? null;
                  void inspectSelectedFile(dropped);
                }}
                onClick={() => fileInputRef.current?.click()}
              >
                <strong style={{ fontSize: "0.95rem" }}>
                  {file ? file.name : "Drop a scanned Telugu PDF here, or click to browse"}
                </strong>
                <span className="hint-text">
                  Max {maxUploadMb} MB · Up to {maxPdfPages} pages · Stored locally read-only
                </span>
                <input
                  ref={fileInputRef}
                  type="file"
                  accept="application/pdf,.pdf"
                  aria-label="Choose PDF file"
                  style={{ display: "none" }}
                  onChange={(e) => void inspectSelectedFile(e.target.files?.[0] ?? null)}
                />
                <button
                  type="button"
                  className="btn-compact"
                  onClick={(e) => {
                    e.stopPropagation();
                    fileInputRef.current?.click();
                  }}
                >
                  Browse PDF File…
                </button>
              </div>

              {fileError && (
                <div className="status-banner error" role="alert">
                  {fileError}
                </div>
              )}

              {file && !fileError && (
                <div
                  className="panel-card"
                  style={{ display: "flex", alignItems: "center", gap: "0.85rem" }}
                >
                  {previewDataUrl && (
                    <img
                      src={previewDataUrl}
                      alt="PDF page 1 preview"
                      style={{
                        width: 72,
                        height: "auto",
                        border: "1px solid var(--border)",
                        borderRadius: "0.35rem",
                      }}
                    />
                  )}
                  <div>
                    <strong>{file.name}</strong>
                    <div className="hint-text">
                      Size: {(file.size / (1024 * 1024)).toFixed(2)} MB
                      {inspectingPdf
                        ? " · Inspecting pages…"
                        : detectedPageCount !== null
                          ? ` · ${detectedPageCount} page(s) detected`
                          : " · Validated PDF"}
                    </div>
                  </div>
                </div>
              )}
            </div>
          )}

          {step === 2 && (
            <div style={{ display: "flex", flexDirection: "column", gap: "0.7rem" }}>
              <label className="hint-text">
                Book Title *
                <input
                  type="text"
                  lang="te"
                  required
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                  placeholder="e.g., అమరావతి కథలు"
                  style={{ width: "100%", marginTop: "0.2rem" }}
                />
              </label>

              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "0.6rem" }}>
                <label className="hint-text">
                  Author (optional)
                  <input
                    type="text"
                    lang="te"
                    value={author}
                    onChange={(e) => setAuthor(e.target.value)}
                    placeholder="Author name"
                    style={{ width: "100%", marginTop: "0.2rem" }}
                  />
                </label>

                <label className="hint-text">
                  Language
                  <select
                    aria-label="Book language"
                    value={languageCode}
                    onChange={(e) => setLanguageCode(e.target.value)}
                    style={{ width: "100%", marginTop: "0.2rem" }}
                  >
                    <option value="te">Telugu (తెలుగు)</option>
                  </select>
                </label>
              </div>

              <div style={{ display: "grid", gridTemplateColumns: "1fr 140px", gap: "0.6rem" }}>
                <label className="hint-text">
                  Subject / Category (optional)
                  <input
                    type="text"
                    list="book-subject-presets"
                    value={subject}
                    onChange={(e) => setSubject(e.target.value)}
                    placeholder="Literature, Poetry, History…"
                    style={{ width: "100%", marginTop: "0.2rem" }}
                  />
                  <datalist id="book-subject-presets">
                    {SUBJECT_PRESETS.map((s) => (
                      <option key={s} value={s} />
                    ))}
                  </datalist>
                </label>

                <label className="hint-text">
                  Publication Year
                  <input
                    type="number"
                    min={1500}
                    max={2100}
                    value={publicationYear}
                    onChange={(e) => setPublicationYear(e.target.value)}
                    placeholder="e.g. 1968"
                    style={{ width: "100%", marginTop: "0.2rem" }}
                  />
                </label>
              </div>

              <label className="hint-text">
                Orthography / Style Profile
                <select
                  aria-label="Orthography profile"
                  value={orthographyProfile}
                  onChange={(e) => setOrthographyProfile(e.target.value)}
                  style={{ width: "100%", marginTop: "0.2rem" }}
                >
                  <option value="unspecified">Unspecified</option>
                  <option value="classical_granthika">Classical / Granthika Telugu</option>
                  <option value="modern_vyavaharika">Modern / Vyavaharika Telugu</option>
                  <option value="mixed">Mixed Classical &amp; Modern</option>
                </select>
              </label>

              <label className="hint-text">
                Description / Notes (optional)
                <textarea
                  rows={2}
                  lang="te"
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  placeholder="Edition notes, publisher details, or proofreading guidelines…"
                  style={{ width: "100%", marginTop: "0.2rem" }}
                />
              </label>

              <label className="inline-check-label">
                <input
                  type="checkbox"
                  checked={trainingConsent}
                  onChange={(e) => setTrainingConsent(e.target.checked)}
                />
                <span>
                  Save verified line image crops for future offline visual OCR training datasets
                </span>
              </label>
            </div>
          )}

          {step === 3 && (
            <div style={{ display: "flex", flexDirection: "column", gap: "0.8rem" }}>
              <fieldset
                style={{
                  border: "1px solid var(--border)",
                  borderRadius: "0.55rem",
                  padding: "0.7rem",
                  display: "flex",
                  flexDirection: "column",
                  gap: "0.45rem",
                }}
              >
                <legend style={{ fontWeight: 650, fontSize: "0.86rem", paddingInline: "0.3rem" }}>
                  After Creating Book
                </legend>
                <label className="inline-check-label">
                  <input
                    type="radio"
                    name="post-create-action"
                    checked={postAction === "calibrate_5"}
                    onChange={() => setPostAction("calibrate_5")}
                  />
                  <span>
                    <strong>Recommended:</strong> Start 5-page Calibration OCR (review 5 pages first so
                    remaining pages learn this book&rsquo;s spellings)
                  </span>
                </label>
                {postAction === "calibrate_5" && (
                  <div
                    style={{
                      display: "grid",
                      gridTemplateColumns: "1fr 1fr",
                      gap: "0.5rem",
                      paddingInlineStart: "1.4rem",
                    }}
                  >
                    <label className="hint-text">
                      Start from PDF page
                      <input
                        type="number"
                        min={1}
                        max={detectedPageCount ?? 9999}
                        value={calibrationStartPage}
                        onChange={(e) => setCalibrationStartPage(Math.max(1, Number(e.target.value) || 1))}
                        style={{ width: "100%", marginTop: "0.2rem" }}
                      />
                    </label>
                    <label className="hint-text">
                      Calibration pages
                      <input
                        type="number"
                        min={1}
                        max={20}
                        value={calibrationPageCount}
                        onChange={(e) => setCalibrationPageCount(Math.max(1, Number(e.target.value) || 5))}
                        style={{ width: "100%", marginTop: "0.2rem" }}
                      />
                    </label>
                  </div>
                )}
                <label className="inline-check-label">
                  <input
                    type="radio"
                    name="post-create-action"
                    checked={postAction === "full_ocr"}
                    onChange={() => setPostAction("full_ocr")}
                  />
                  <span>Start Full-Book OCR immediately</span>
                </label>
                <label className="inline-check-label">
                  <input
                    type="radio"
                    name="post-create-action"
                    checked={postAction === "later"}
                    onChange={() => setPostAction("later")}
                  />
                  <span>Create book only — I will start OCR later</span>
                </label>
              </fieldset>

              {postAction !== "later" && (
                <div style={{ display: "grid", gridTemplateColumns: "1fr 130px", gap: "0.6rem" }}>
                  <div style={{ display: "flex", flexDirection: "column", gap: "0.4rem" }}>
                    <span className="hint-text">OCR Engines</span>
                    <label className="inline-check-label">
                      <input
                        type="checkbox"
                        checked={usePaddle && paddleAvailable}
                        disabled={!paddleAvailable}
                        onChange={(e) => setUsePaddle(e.target.checked)}
                      />
                      <span>
                        {formatEngineLabel("paddle_ppocrv5_te")}
                        {!paddleAvailable ? " (Unavailable)" : ""}
                      </span>
                    </label>
                    <label className="inline-check-label">
                      <input
                        type="checkbox"
                        checked={useTesseract && tessAvailable}
                        disabled={!tessAvailable}
                        onChange={(e) => setUseTesseract(e.target.checked)}
                      />
                      <span>
                        {formatEngineLabel("tesseract_tel_best")}
                        {!tessAvailable ? " (Unavailable)" : ""}
                      </span>
                    </label>
                  </div>

                  <label className="hint-text">
                    Render DPI
                    <select
                      aria-label="Default render DPI"
                      value={renderDpi}
                      onChange={(e) => setRenderDpi(Number(e.target.value))}
                      style={{ width: "100%", marginTop: "0.25rem" }}
                    >
                      <option value={200}>200 DPI</option>
                      <option value={300}>300 DPI (Default)</option>
                      <option value={400}>400 DPI</option>
                    </select>
                  </label>
                </div>
              )}
            </div>
          )}

          {step === 4 && (
            <div className="panel-card" style={{ display: "flex", flexDirection: "column", gap: "0.45rem" }}>
              <h3 style={{ margin: 0, fontSize: "0.96rem" }}>Ready to Create Book</h3>
              <p style={{ margin: 0 }}>
                <strong>Title:</strong> <span lang="te">{title}</span>
              </p>
              {author && (
                <p style={{ margin: 0 }}>
                  <strong>Author:</strong> <span lang="te">{author}</span>
                </p>
              )}
              {subject && (
                <p style={{ margin: 0 }}>
                  <strong>Subject:</strong> {subject}
                </p>
              )}
              <p style={{ margin: 0 }}>
                <strong>PDF File:</strong> {file?.name}
                {detectedPageCount !== null ? ` (${detectedPageCount} pages)` : ""}
              </p>
              <p style={{ margin: 0 }}>
                <strong>Processing:</strong>{" "}
                {postAction === "calibrate_5"
                  ? `Calibrate ${calibrationPageCount} page(s) starting at PDF page ${calibrationStartPage}`
                  : postAction === "full_ocr"
                    ? "Start full-book OCR immediately"
                    : "Create book only (start OCR later)"}
              </p>
              <p className="hint-text" style={{ margin: "0.3rem 0 0" }}>
                Book isolation guarantee: PDF scans, OCR output, manual corrections, reference
                pages, and book-specific memory are stored strictly under this book&rsquo;s ID.
              </p>
            </div>
          )}
        </div>

        <div className="modal-footer">
          <button
            type="button"
            disabled={busy}
            onClick={() => (step === 1 ? onClose() : setStep((s) => (s - 1) as 1 | 2 | 3 | 4))}
          >
            {step === 1 ? "Cancel" : "← Back"}
          </button>

          {step < 4 ? (
            <button
              type="button"
              className="primary"
              disabled={(step === 1 && !canProceedStep1) || (step === 2 && !canProceedStep2)}
              onClick={() => setStep((s) => (s + 1) as 1 | 2 | 3 | 4)}
            >
              Next →
            </button>
          ) : (
            <button
              type="button"
              className="primary"
              disabled={busy || !canProceedStep1 || !canProceedStep2}
              onClick={() => void handleFinishCreate()}
            >
              {busy ? "Creating Book…" : "Create Book"}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
