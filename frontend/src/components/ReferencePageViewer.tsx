import { useState } from "react";
import { promoteReferenceCorrection, resolveAppUrl } from "../api/client";
import type { ReferenceBlockItem, ReferencePageDetailResponse } from "../types/api";
import {
  formatCorrectionScope,
  formatCorrectionType,
  formatEngineLabel,
  formatReviewStatus,
} from "../utils/formatters";
import { diffTeluguGraphemes } from "../utils/teluguDiff";

interface ReferencePageViewerProps {
  detail: ReferencePageDetailResponse | null;
  loading: boolean;
  onOpenForEditing: (pageNumber: number) => void;
  onRulePromoted?: () => void;
  onStatusBanner?: (kind: "info" | "success" | "error", text: string) => void;
}

export function ReferencePageViewer({
  detail,
  loading,
  onOpenForEditing,
  onRulePromoted,
  onStatusBanner,
}: ReferencePageViewerProps) {
  const [onlyEditedLines, setOnlyEditedLines] = useState(false);
  const [promoteBlockId, setPromoteBlockId] = useState<string | null>(null);
  const [promoteIncorrect, setPromoteIncorrect] = useState("");
  const [promoteCorrected, setPromoteCorrected] = useState("");
  const [promoteScope, setPromoteScope] = useState<"book_only" | "global_suggestion">("book_only");
  const [promoteType, setPromoteType] = useState("");
  const [busyPromote, setBusyPromote] = useState(false);

  if (loading) {
    return (
      <div className="reference-viewer-pane" style={{ padding: "1.2rem" }}>
        <p className="hint-text">Loading reference page snapshot…</p>
      </div>
    );
  }

  if (!detail) {
    return (
      <div className="reference-viewer-pane" style={{ padding: "1.2rem" }}>
        <h3 style={{ marginTop: 0 }}>Select a Reference Page</h3>
        <p className="hint-text">
          Choose any manually corrected or approved page on the left to inspect its scanned image,
          original OCR output, corrected Telugu text, inline diff, and learned book rules in
          read-only mode.
        </p>
      </div>
    );
  }

  const visibleBlocks = onlyEditedLines
    ? detail.blocks.filter((b) => b.is_edited)
    : detail.blocks;

  function openPromoteForm(blk: ReferenceBlockItem) {
    setPromoteBlockId(blk.block_id);
    setPromoteIncorrect(blk.raw_text.trim());
    setPromoteCorrected(blk.current_text.trim());
    setPromoteScope("book_only");
    setPromoteType("");
  }

  async function handlePromoteSubmit(e: React.FormEvent, blk: ReferenceBlockItem) {
    e.preventDefault();
    if (!detail || !promoteIncorrect.trim() || !promoteCorrected.trim()) return;
    setBusyPromote(true);
    try {
      await promoteReferenceCorrection(detail.book_id, {
        incorrect_text: promoteIncorrect.trim(),
        corrected_text: promoteCorrected.trim(),
        scope: promoteScope,
        correction_type: promoteType || null,
        source_page_number: detail.page_number,
        source_ocr_block_id: blk.block_id,
      });
      setPromoteBlockId(null);
      onRulePromoted?.();
      onStatusBanner?.(
        "success",
        `Promoted "${promoteIncorrect.trim()} → ${promoteCorrected.trim()}" to ${
          promoteScope === "book_only" ? "Book Memory" : "Global Memory"
        }.`,
      );
    } catch (err) {
      onStatusBanner?.(
        "error",
        err instanceof Error ? err.message : "Failed to promote correction to memory.",
      );
    } finally {
      setBusyPromote(false);
    }
  }

  return (
    <section className="reference-viewer-pane" aria-label={`Reference viewer for page ${detail.page_number}`}>
      <div className="pane-toolbar">
        <div className="badge-row">
          <strong>Page {detail.page_number}</strong>
          <span className="badge">Read-Only Reference</span>
          <span
            className={`badge ${
              detail.review_status === "approved"
                ? "ok"
                : detail.review_status === "needs_attention"
                  ? "warn"
                  : ""
            }`.trim()}
          >
            {formatReviewStatus(detail.review_status)}
          </span>
          {detail.primary_engine && (
            <span className="badge">{formatEngineLabel(detail.primary_engine)}</span>
          )}
          <span
            className={`badge ${detail.has_training_samples ? "ok" : ""}`.trim()}
            title="Reflects actual persisted visual training crops in PostgreSQL (never assumed from approval alone)"
          >
            {detail.has_training_samples
              ? `Training Crops: ${detail.training_crops_count}`
              : "No Visual Training Crops"}
          </span>
        </div>

        <div className="toolbar-group toolbar-end">
          <button
            type="button"
            className="btn-compact"
            aria-pressed={onlyEditedLines}
            onClick={() => setOnlyEditedLines((v) => !v)}
          >
            Edited Only ({detail.edited_blocks_count})
          </button>
          <button
            type="button"
            className="primary btn-compact"
            onClick={() => onOpenForEditing(detail.page_number)}
          >
            Open Page {detail.page_number} for Editing
          </button>
        </div>
      </div>

      <div className="reference-viewer-scroll">
        <div className="reference-viewer-split">
          {/* Left: Read-only scan image */}
          <div className="reference-scan-frame">
            <img
              src={resolveAppUrl(`/api/v1/books/${detail.book_id}/pages/${detail.page_number}/image`)}
              alt={`Original scanned page ${detail.page_number}`}
              loading="lazy"
            />
          </div>

          {/* Right: Original OCR vs Corrected Telugu + Learned Rules */}
          <div style={{ display: "flex", flexDirection: "column", gap: "0.75rem" }}>
            {detail.learned_rules.length > 0 && (
              <div className="panel-card" style={{ padding: "0.65rem 0.75rem" }}>
                <strong style={{ fontSize: "0.86rem" }}>
                  Book-Specific Learned Rules from Page {detail.page_number} ({detail.learned_rules.length})
                </strong>
                <div className="badge-row" style={{ marginTop: "0.45rem" }}>
                  {detail.learned_rules.map((rule) => (
                    <span key={rule.correction_id} className="autocorrect-chip">
                      <span className="telugu-text" lang="te">
                        {rule.incorrect_text} → <strong>{rule.corrected_text}</strong>
                      </span>
                      <span className="autocorrect-meta">
                        {formatCorrectionScope(rule.scope)}
                        {rule.correction_type ? ` · ${formatCorrectionType(rule.correction_type)}` : ""}
                        {` · +${rule.approved_count}`}
                      </span>
                    </span>
                  ))}
                </div>
              </div>
            )}

            {visibleBlocks.length === 0 ? (
              <div className="panel-card">
                <p className="hint-text" style={{ margin: 0 }}>
                  {onlyEditedLines
                    ? "No lines on this page differ from raw OCR."
                    : detail.digital_text_content
                      ? "Born-digital page (no OCR blocks)."
                      : "No OCR lines available for this page."}
                </p>
                {detail.digital_text_content && (
                  <pre className="telugu-text" lang="te" style={{ whiteSpace: "pre-wrap", marginTop: "0.5rem" }}>
                    {detail.digital_text_content}
                  </pre>
                )}
              </div>
            ) : (
              visibleBlocks.map((blk) => {
                const diffParts = blk.is_edited
                  ? diffTeluguGraphemes(blk.raw_text, blk.current_text)
                  : null;
                const isPromoting = promoteBlockId === blk.block_id;
                return (
                  <article key={blk.block_id} className="panel-card" style={{ padding: "0.65rem 0.75rem" }}>
                    <div className="badge-row" style={{ justifyContent: "space-between", marginBottom: "0.35rem" }}>
                      <div className="badge-row">
                        <span className="badge">Line {blk.block_index + 1}</span>
                        {blk.is_edited && <span className="badge ok">Manually Corrected</span>}
                        {blk.latest_action === "approved" && !blk.is_edited && (
                          <span className="badge">Confirmed OCR</span>
                        )}
                        {blk.has_training_sample && (
                          <span className="badge ok">Training Crop</span>
                        )}
                      </div>
                      {blk.is_edited && (
                        <button
                          type="button"
                          className="btn-compact"
                          onClick={() =>
                            isPromoting ? setPromoteBlockId(null) : openPromoteForm(blk)
                          }
                        >
                          {isPromoting ? "Cancel" : "Promote to Book Memory"}
                        </button>
                      )}
                    </div>

                    {blk.is_edited && (
                      <div className="raw-ocr-box" style={{ marginBottom: "0.35rem" }}>
                        <span className="hint-text">Original OCR: </span>
                        <span className="telugu-text" lang="te">
                          {blk.raw_text}
                        </span>
                      </div>
                    )}

                    <div className="telugu-text" lang="te" style={{ fontSize: "1.12rem" }}>
                      {diffParts ? (
                        <span className="diff-inline">
                          {diffParts.map((part, idx) =>
                            part.kind === "equal" ? (
                              <span key={idx}>{part.text}</span>
                            ) : part.kind === "del" ? (
                              <del key={idx} className="diff-del">
                                {part.text}
                              </del>
                            ) : (
                              <ins key={idx} className="diff-ins">
                                {part.text}
                              </ins>
                            ),
                          )}
                        </span>
                      ) : (
                        blk.current_text
                      )}
                    </div>

                    {isPromoting && (
                      <form
                        onSubmit={(e) => void handlePromoteSubmit(e, blk)}
                        style={{
                          marginTop: "0.55rem",
                          padding: "0.6rem",
                          borderRadius: "0.5rem",
                          background: "var(--surface-muted)",
                          display: "flex",
                          flexDirection: "column",
                          gap: "0.45rem",
                        }}
                      >
                        <strong style={{ fontSize: "0.82rem" }}>
                          Promote Reusable Correction Rule (isolated to this book by default)
                        </strong>
                        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "0.45rem" }}>
                          <label className="hint-text">
                            OCR Incorrect Word/Phrase
                            <input
                              type="text"
                              lang="te"
                              value={promoteIncorrect}
                              onChange={(e) => setPromoteIncorrect(e.target.value)}
                              style={{ width: "100%", marginTop: "0.2rem" }}
                              required
                            />
                          </label>
                          <label className="hint-text">
                            Verified Telugu Spelling
                            <input
                              type="text"
                              lang="te"
                              value={promoteCorrected}
                              onChange={(e) => setPromoteCorrected(e.target.value)}
                              style={{ width: "100%", marginTop: "0.2rem" }}
                              required
                            />
                          </label>
                        </div>
                        <div className="badge-row">
                          <select
                            aria-label="Promoted rule scope"
                            value={promoteScope}
                            onChange={(e) =>
                              setPromoteScope(
                                e.target.value as "book_only" | "global_suggestion",
                              )
                            }
                          >
                            <option value="book_only">This Book Only (recommended)</option>
                            <option value="global_suggestion">Global Suggestion</option>
                          </select>
                          <select
                            aria-label="Promoted rule category"
                            value={promoteType}
                            onChange={(e) => setPromoteType(e.target.value)}
                          >
                            <option value="">Category (optional)</option>
                            <option value="glyph_confusion">Glyph confusion</option>
                            <option value="vowel_sign">Vowel sign</option>
                            <option value="conjunct_or_virama">Conjunct / Virama</option>
                            <option value="word_boundary">Word boundary</option>
                          </select>
                          <button
                            type="submit"
                            className="primary btn-compact"
                            disabled={busyPromote}
                          >
                            {busyPromote ? "Saving…" : "Save Rule"}
                          </button>
                        </div>
                      </form>
                    )}

                    {blk.edit_history.length > 0 && (
                      <details style={{ marginTop: "0.4rem" }}>
                        <summary className="hint-text" style={{ cursor: "pointer" }}>
                          Correction history ({blk.edit_history.length})
                        </summary>
                        <ul className="edit-history-list" style={{ marginTop: "0.3rem" }}>
                          {blk.edit_history.map((evt) => (
                            <li key={evt.edit_id}>
                              <span className="badge">{evt.action}</span>{" "}
                              <span className="telugu-text" lang="te">
                                {evt.edited_text}
                              </span>
                            </li>
                          ))}
                        </ul>
                      </details>
                    )}
                  </article>
                );
              })
            )}
          </div>
        </div>
      </div>
    </section>
  );
}
