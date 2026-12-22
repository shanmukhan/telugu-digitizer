import { useEffect, useState } from "react";

interface HelpCenterDialogProps {
  open: boolean;
  initialTopic?: string;
  onClose: () => void;
  onReplayOnboarding?: () => void;
}

interface HelpTopic {
  id: string;
  title: string;
  summary: string;
  steps: string[];
  note?: string;
}

const HELP_TOPICS: HelpTopic[] = [
  {
    id: "getting-started",
    title: "1. Getting Started",
    summary:
      "Telugu Digitizer is a local-first studio for turning scanned printed Telugu books into faithfully proofread DOCX and UTF-8 TXT documents.",
    steps: [
      "Upload a scanned Telugu PDF via ＋ New Book.",
      "Run a 5-page Calibration OCR batch first so the studio can learn this book's recurring OCR quirks and spellings.",
      "Proofread and approve those 5 pages side-by-side against the scan.",
      "Process the remaining pages — your book's approved rules and vocabulary are applied safely as reviewable suggestions.",
      "Inspect previously corrected pages anytime in Reference Library, and export clean DOCX or TXT when ready.",
    ],
  },
  {
    id: "create-book",
    title: "2. How to Create a Book",
    summary:
      "Each book is completely isolated with its own PDF, scanned images, OCR runs, manual edits, reference library, and book-specific memory.",
    steps: [
      "Click ＋ New Book in the top header (or open Manage Books).",
      "Drop or browse a PDF file — the wizard checks file format, size, and previews page 1.",
      "Enter title, author, subject/category, publication year, and orthography style (Classical/Granthika or Modern).",
      "Choose whether to start 5-page Calibration immediately, run Full-Book OCR, or start OCR later.",
    ],
  },
  {
    id: "upload-process-pdf",
    title: "3. Upload & Process a PDF",
    summary:
      "OCR runs asynchronously in the background so you can proofread completed pages while remaining pages are still processing.",
    steps: [
      "Use the OCR status pill in the header to open OCR settings, check live progress, pause/cancel, or resume.",
      "PaddleOCR PP-OCRv5 provides higher Telugu accuracy; Tesseract 5 Telugu provides fast drafts and acts as a second comparator engine.",
      "The workspace separates OCR Processing progress from Proofreading Approval progress so you always know what has been recognized vs human-verified.",
    ],
  },
  {
    id: "proofread-page",
    title: "4. Proofread a Page",
    summary:
      "The Proofread workspace shows the original scan on the left and editable Telugu lines on the right.",
    steps: [
      "Click any line on the scan or in the editor to expand it and inspect confidence, comparator disagreements, and memory suggestions.",
      "Use Flagged (N) and Next Issue ▾ to focus directly on lines that need human verification.",
      "Press Ctrl/⌘+S to save draft edits without marking the page approved yet.",
      "Click Approve Page (or Approve & Next) when all lines on the page are verified, or ⚑ Flag Page to revisit later.",
    ],
  },
  {
    id: "manual-corrections",
    title: "5. Manually Correct OCR Output",
    summary:
      "Original raw OCR output is immutable and never overwritten. Every manual correction is stored as an append-only revision.",
    steps: [
      "Edit any Telugu line directly or toggle the on-screen Telugu InScript / Phonetic keyboard from Settings or ⋯ More.",
      "By default, a single-line manual edit applies to This occurrence only — it does not silently become a global rule.",
      "Check Save to book memory to save a recurring OCR mistake into this book's memory, or click + Global Word to add a valid Telugu word to the shared custom dictionary.",
    ],
  },
  {
    id: "book-learning",
    title: "6. Build Book-Specific Learning",
    summary:
      "Approving manually corrected pages harvests recurring OCR word mistakes, book vocabulary, context bigrams, and recurring character confusion patterns.",
    steps: [
      "Approve 5 or more representative pages first (calibration batch).",
      "Subsequent OCR runs and Reprocess OCR retrieve ONLY approved knowledge from THIS book — unapproved drafts and other books are strictly isolated.",
      "Valid Telugu words and classical author spellings are protected by context checks so ambiguous words are never blindly replaced globally.",
    ],
    note: "Transparency note: Book-specific learning uses retrieval-assisted post-OCR contextual rules and book vocabulary — neural OCR model weights are pinned and are not retrained live.",
  },
  {
    id: "reference-library",
    title: "7. Review Previously Corrected Pages",
    summary:
      "Use Reference Library to look up how you previously spelled a character name, place name, or literary term on earlier pages.",
    steps: [
      "Open Reference Library from the top navigation bar or open Quick Reference Lookup from ⋯ More while editing (your unsaved edits are preserved).",
      "Search any corrected Telugu word or filter by Approved, Corrected, Has Rules, or Training Crops.",
      "Inspect the read-only scan, original OCR, inline diff, edit history, and learned rules — or click Promote to Book Memory / Open Page for Editing.",
    ],
  },
  {
    id: "reprocess-page",
    title: "8. Rerun OCR on One Page",
    summary:
      "Reprocess OCR lets you rerun OCR on a single page using your latest book-specific learning without reprocessing the entire book or losing edits.",
    steps: [
      "Click ↻ Reprocess OCR on the scan toolbar or inside the editor's ⋯ More menu.",
      "Select OCR engine, DPI, preprocessing profile, and which book-learning options to apply (all supported options are enabled by default).",
      "When finished, click Compare New OCR to inspect line-by-line differences against your current text.",
      "Choose Accept New OCR, Reject New OCR, or Restore Previous Version anytime.",
    ],
  },
  {
    id: "dictionary",
    title: "9. Use the Telugu Dictionary",
    summary:
      "Look up Telugu or English words offline, check spelling on passages, and maintain your own custom Telugu vocabulary.",
    steps: [
      "Press Ctrl/⌘+D inside any editor line (or click Dictionary) for an instant popup lookup without leaving the page.",
      "Open the Dictionary tab to search 139,000+ Telugu words, inspect definitions, run passage spell-checks, or manage Custom Words.",
    ],
  },
  {
    id: "export-book",
    title: "10. Export a Completed Book",
    summary:
      "Export your proofread Telugu text as Page-Preserving DOCX, Editable-Flow DOCX, or UTF-8 TXT with full validation and provenance manifest.",
    steps: [
      "Open the Export tab and choose DOCX or UTF-8 TXT.",
      "Pick Human-Reviewed text (uses your verified edits and headings) or Raw OCR for archival comparison.",
      "Download the generated document and optional JSON provenance manifest.",
    ],
  },
  {
    id: "shortcuts",
    title: "Keyboard Shortcuts",
    summary: "Fast keyboard workflow designed to stay compatible with native Telugu IMEs.",
    steps: [
      "Ctrl/⌘ + S — Save draft line edits on current page (without approving)",
      "Ctrl/⌘ + Shift + Enter — Save all edits & Approve Page",
      "Ctrl/⌘ + Enter (inside a line) — Save/Approve current line & move to next line",
      "Alt + Left / Alt + Right — Previous / Next Page",
      "Alt + Up / Alt + Down — Previous / Next Line in editor",
      "Ctrl/⌘ + Z / Ctrl/⌘ + Shift + Z — Undo / Redo committed line edit",
      "Ctrl/⌘ + D — Quick Telugu Dictionary lookup for word at cursor",
      "[ — Toggle collapsible Pages sidebar",
      "Ctrl/⌘ + / or ? — Open Help Center & Shortcuts",
    ],
  },
];

export function HelpCenterDialog({
  open,
  initialTopic = "getting-started",
  onClose,
  onReplayOnboarding,
}: HelpCenterDialogProps) {
  const [activeId, setActiveId] = useState(initialTopic);

  useEffect(() => {
    if (open) {
      setActiveId(initialTopic);
    }
  }, [open, initialTopic]);

  useEffect(() => {
    if (!open) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") onClose();
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  if (!open) return null;

  const activeTopic = HELP_TOPICS.find((t) => t.id === activeId) ?? HELP_TOPICS[0];

  return (
    <div
      className="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="help-center-title"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="modal-dialog wide-modal">
        <div className="modal-header">
          <div>
            <h2 id="help-center-title" style={{ margin: 0 }}>
              Help Center &amp; Workflow Guide
            </h2>
            <p className="hint-text" style={{ margin: "0.2rem 0 0" }}>
              Step-by-step guides, feature explanations, and keyboard shortcuts.
            </p>
          </div>
          <div className="badge-row">
            {onReplayOnboarding && (
              <button
                type="button"
                className="btn-compact"
                onClick={() => {
                  onReplayOnboarding();
                  onClose();
                }}
              >
                Show First-Time Walkthrough
              </button>
            )}
            <button type="button" className="btn-compact" onClick={onClose}>
              ✕
            </button>
          </div>
        </div>

        <div className="modal-body">
          <div className="help-center-grid">
            <nav className="help-topic-nav" aria-label="Help topics">
              {HELP_TOPICS.map((topic) => (
                <button
                  key={topic.id}
                  type="button"
                  className={`help-topic-btn ${topic.id === activeTopic.id ? "active" : ""}`.trim()}
                  aria-current={topic.id === activeTopic.id ? "page" : undefined}
                  onClick={() => setActiveId(topic.id)}
                >
                  {topic.title}
                </button>
              ))}
            </nav>

            <article style={{ display: "flex", flexDirection: "column", gap: "0.65rem" }}>
              <h3 style={{ margin: 0 }}>{activeTopic.title}</h3>
              <p style={{ margin: 0 }}>{activeTopic.summary}</p>
              <ol style={{ margin: 0, paddingInlineStart: "1.25rem", display: "flex", flexDirection: "column", gap: "0.45rem" }}>
                {activeTopic.steps.map((step, idx) => (
                  <li key={idx}>{step}</li>
                ))}
              </ol>
              {activeTopic.note && (
                <div className="reprocess-banner" style={{ marginTop: "0.4rem" }}>
                  {activeTopic.note}
                </div>
              )}

              <div
                className="panel-card"
                style={{ marginTop: "auto", background: "var(--surface-muted)" }}
              >
                <strong style={{ fontSize: "0.84rem" }}>Core Data Safety Guarantees</strong>
                <p className="hint-text" style={{ margin: "0.3rem 0 0" }}>
                  • 100% local processing · Source PDF stored read-only · Raw OCR output is never
                  overwritten · Book-specific corrections never leak across books · Single-page OCR
                  reprocessing requires explicit comparison and approval before replacing active text.
                </p>
              </div>
            </article>
          </div>
        </div>
      </div>
    </div>
  );
}
