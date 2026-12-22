import { useEffect, useState } from "react";
import type { PageReprocessCompareResponse } from "../types/api";
import { formatEngineLabel, formatReviewStatus } from "../utils/formatters";
import { diffTeluguGraphemes } from "../utils/teluguDiff";

interface ReprocessCompareDialogProps {
  open: boolean;
  comparison: PageReprocessCompareResponse | null;
  loading: boolean;
  busyDecision: boolean;
  onClose: () => void;
  onDecision: (decision: "accept" | "reject" | "restore_previous") => Promise<void>;
}

export function ReprocessCompareDialog({
  open,
  comparison,
  loading,
  busyDecision,
  onClose,
  onDecision,
}: ReprocessCompareDialogProps) {
  const [viewTab, setViewTab] = useState<"lines" | "fulltext">("lines");

  useEffect(() => {
    if (!open) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape" && !busyDecision) onClose();
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [open, busyDecision, onClose]);

  if (!open) return null;

  const isPending = comparison?.candidate_status === "pending_review";
  const isAccepted = comparison?.candidate_status === "accepted";

  return (
    <div
      className="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="reprocess-compare-title"
      onClick={(e) => {
        if (e.target === e.currentTarget && !busyDecision) onClose();
      }}
    >
      <div className="modal-dialog wide-modal">
        <div className="modal-header">
          <div>
            <h2 id="reprocess-compare-title" style={{ margin: 0 }}>
              Compare OCR Result — Page {comparison?.page_number ?? ""}
            </h2>
            {comparison && (
              <div className="badge-row" style={{ marginTop: "0.3rem" }}>
                <span className="badge">
                  Previous: {formatEngineLabel(comparison.previous_engine)}
                </span>
                <span className="badge ok">
                  Candidate: {formatEngineLabel(comparison.candidate_engine)}
                </span>
                <span className="badge">
                  Changed Lines: {comparison.changed_lines_count} /{" "}
                  {Math.max(comparison.previous_line_count, comparison.candidate_line_count)}
                </span>
                <span className="badge">
                  Book Rules Applied: {comparison.applied_rules_count}
                </span>
              </div>
            )}
          </div>
          <button type="button" className="btn-compact" disabled={busyDecision} onClick={onClose}>
            ✕
          </button>
        </div>

        <div className="modal-body" style={{ display: "flex", flexDirection: "column", gap: "0.75rem" }}>
          {loading || !comparison ? (
            <p className="hint-text">Loading side-by-side comparison…</p>
          ) : (
            <>
              {(comparison.is_page_approved || comparison.has_manual_edits) && isPending && (
                <div className="reprocess-banner warn" style={{ marginBottom: 0 }}>
                  <strong>Data safety check:</strong> This page is currently{" "}
                  <strong>{formatReviewStatus(comparison.page_review_status)}</strong>
                  {comparison.has_manual_edits ? " with manual corrections" : ""}. Accepting replaces
                  the active draft on Page {comparison.page_number} and keeps the previous version
                  available via <strong>Restore Previous Version</strong>.
                </div>
              )}

              {comparison.applied_rules.length > 0 && (
                <div className="panel-card" style={{ padding: "0.6rem 0.75rem" }}>
                  <strong style={{ fontSize: "0.84rem" }}>
                    Book-Specific Learning Rules Applied ({comparison.applied_rules.length})
                  </strong>
                  <div className="badge-row" style={{ marginTop: "0.4rem" }}>
                    {comparison.applied_rules.map((rule, idx) => (
                      <span key={`${rule.original}-${idx}`} className="autocorrect-chip" title={rule.reason}>
                        <span className="telugu-text" lang="te">
                          {rule.original} → <strong>{rule.replacement}</strong>
                        </span>
                        <span className="autocorrect-meta">
                          {Math.round(rule.confidence * 100)}%
                        </span>
                      </span>
                    ))}
                  </div>
                </div>
              )}

              <div className="segmented-control" role="group" aria-label="Comparison display mode">
                <button
                  type="button"
                  className="btn-compact"
                  aria-pressed={viewTab === "lines"}
                  onClick={() => setViewTab("lines")}
                >
                  Line-by-Line Diff
                </button>
                <button
                  type="button"
                  className="btn-compact"
                  aria-pressed={viewTab === "fulltext"}
                  onClick={() => setViewTab("fulltext")}
                >
                  Full Page Comparison
                </button>
              </div>

              {viewTab === "lines" ? (
                <div
                  style={{
                    border: "1px solid var(--border)",
                    borderRadius: "0.55rem",
                    overflow: "hidden",
                  }}
                >
                  <div
                    className="compare-line-row"
                    style={{
                      background: "var(--surface-muted)",
                      fontWeight: 650,
                      fontSize: "0.8rem",
                    }}
                  >
                    <span>#</span>
                    <span>Current / Previous Text</span>
                    <span>New Candidate OCR (with Book Learning)</span>
                  </div>
                  {comparison.line_diffs.map((row) => {
                    const prevTxt = row.previous_current_text ?? "";
                    const candTxt = row.candidate_text ?? "";
                    const ops =
                      row.changed && prevTxt && candTxt
                        ? diffTeluguGraphemes(prevTxt, candTxt)
                        : null;
                    return (
                      <div
                        key={row.line_number}
                        className={`compare-line-row ${row.changed ? "changed" : ""}`.trim()}
                      >
                        <span className="hint-text">{row.line_number}</span>
                        <div className="telugu-text" lang="te">
                          {prevTxt || <span className="hint-text">(none)</span>}
                        </div>
                        <div className="telugu-text" lang="te">
                          {ops ? (
                            <span className="diff-inline">
                              {ops.map((part, idx) =>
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
                            candTxt || <span className="hint-text">(none)</span>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>
              ) : (
                <div className="compare-columns">
                  <div className="panel-card">
                    <h3 style={{ marginTop: 0, fontSize: "0.9rem" }}>
                      Existing Current Text (Manual / Approved)
                    </h3>
                    <pre className="telugu-text" lang="te" style={{ whiteSpace: "pre-wrap", margin: 0 }}>
                      {comparison.previous_current_text || "(empty)"}
                    </pre>
                    {comparison.previous_raw_text !== comparison.previous_current_text && (
                      <details style={{ marginTop: "0.6rem" }}>
                        <summary className="hint-text" style={{ cursor: "pointer" }}>
                          Show Previous Raw OCR
                        </summary>
                        <pre className="telugu-text" lang="te" style={{ whiteSpace: "pre-wrap" }}>
                          {comparison.previous_raw_text}
                        </pre>
                      </details>
                    )}
                  </div>
                  <div className="panel-card">
                    <h3 style={{ marginTop: 0, fontSize: "0.9rem" }}>
                      New Candidate OCR (With Book Learning)
                    </h3>
                    <pre className="telugu-text" lang="te" style={{ whiteSpace: "pre-wrap", margin: 0 }}>
                      {comparison.candidate_learned_text || "(empty)"}
                    </pre>
                    {comparison.candidate_raw_text !== comparison.candidate_learned_text && (
                      <details style={{ marginTop: "0.6rem" }}>
                        <summary className="hint-text" style={{ cursor: "pointer" }}>
                          Show New Candidate Raw OCR (Before Book Rules)
                        </summary>
                        <pre className="telugu-text" lang="te" style={{ whiteSpace: "pre-wrap" }}>
                          {comparison.candidate_raw_text}
                        </pre>
                      </details>
                    )}
                  </div>
                </div>
              )}
            </>
          )}
        </div>

        <div className="modal-footer">
          <button type="button" disabled={busyDecision} onClick={onClose}>
            Close
          </button>
          {isPending && (
            <>
              <button
                type="button"
                className="danger"
                disabled={busyDecision || loading}
                onClick={() => void onDecision("reject")}
              >
                Reject New OCR
              </button>
              <button
                type="button"
                className="primary"
                disabled={busyDecision || loading || comparison?.run_status !== "completed"}
                onClick={() => void onDecision("accept")}
              >
                {busyDecision ? "Applying…" : "Accept New OCR"}
              </button>
            </>
          )}
          {isAccepted && comparison?.previous_primary_run_id && (
            <button
              type="button"
              className="primary"
              disabled={busyDecision || loading}
              onClick={() => void onDecision("restore_previous")}
            >
              {busyDecision ? "Restoring…" : "↩ Restore Previous Version"}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
