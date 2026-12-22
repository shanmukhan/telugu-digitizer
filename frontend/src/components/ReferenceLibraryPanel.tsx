import { useCallback, useEffect, useState } from "react";
import { getBookReferencePage, listBookReferences } from "../api/client";
import type {
  BookSummary,
  ReferenceLibraryResponse,
  ReferencePageDetailResponse,
} from "../types/api";
import { formatReviewStatus } from "../utils/formatters";
import { HelpTip } from "./HelpTip";
import { ReferencePageViewer } from "./ReferencePageViewer";

type ReferenceFilter = "all" | "approved" | "corrected" | "has_rules" | "has_training";

interface ReferenceLibraryPanelProps {
  book: BookSummary;
  initialQuery?: string;
  compactDrawer?: boolean;
  returnPageNumber?: number | null;
  onOpenPageForEditing: (pageNumber: number) => void;
  onReturnToProofread?: () => void;
  onStatusBanner?: (kind: "info" | "success" | "error", text: string) => void;
}

export function ReferenceLibraryPanel({
  book,
  initialQuery = "",
  compactDrawer = false,
  returnPageNumber = null,
  onOpenPageForEditing,
  onReturnToProofread,
  onStatusBanner,
}: ReferenceLibraryPanelProps) {
  const [query, setQuery] = useState(initialQuery);
  const [statusFilter, setStatusFilter] = useState<ReferenceFilter>("all");
  const [correctionType, setCorrectionType] = useState("");
  const [pageNumberFilter, setPageNumberFilter] = useState("");
  const [library, setLibrary] = useState<ReferenceLibraryResponse | null>(null);
  const [loadingList, setLoadingList] = useState(false);
  const [selectedPageNum, setSelectedPageNum] = useState<number | null>(null);
  const [pageDetail, setPageDetail] = useState<ReferencePageDetailResponse | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);

  useEffect(() => {
    setQuery(initialQuery);
  }, [initialQuery]);

  const loadLibrary = useCallback(async () => {
    setLoadingList(true);
    try {
      const parsedPage = Number(pageNumberFilter.trim());
      const res = await listBookReferences(book.book_id, {
        query: query.trim() || undefined,
        statusFilter,
        correctionType: correctionType || undefined,
        pageNumber: Number.isInteger(parsedPage) && parsedPage >= 1 ? parsedPage : null,
      });
      setLibrary(res);
      setSelectedPageNum((prev) => {
        if (prev && res.items.some((i) => i.page_number === prev)) return prev;
        return res.items[0]?.page_number ?? null;
      });
    } catch (err) {
      onStatusBanner?.(
        "error",
        err instanceof Error ? err.message : "Failed to load Reference Library.",
      );
    } finally {
      setLoadingList(false);
    }
  }, [book.book_id, correctionType, onStatusBanner, pageNumberFilter, query, statusFilter]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      void loadLibrary();
    }, 120);
    return () => window.clearTimeout(timer);
  }, [loadLibrary]);

  const loadDetail = useCallback(
    async (pageNum: number) => {
      setLoadingDetail(true);
      try {
        const res = await getBookReferencePage(book.book_id, pageNum);
        setPageDetail(res);
      } catch (err) {
        setPageDetail(null);
        onStatusBanner?.(
          "error",
          err instanceof Error ? err.message : "Failed to load reference page details.",
        );
      } finally {
        setLoadingDetail(false);
      }
    },
    [book.book_id, onStatusBanner],
  );

  useEffect(() => {
    if (selectedPageNum === null) {
      setPageDetail(null);
      return;
    }
    void loadDetail(selectedPageNum);
  }, [selectedPageNum, loadDetail]);

  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        gap: "0.75rem",
        inlineSize: "100%",
        blockSize: compactDrawer ? "100%" : "auto",
        minBlockSize: 0,
      }}
    >
      {/* Header & Summary */}
      <div
        className="panel-card"
        style={{
          padding: "0.85rem 1rem",
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          justifyContent: "space-between",
          gap: "0.75rem",
        }}
      >
        <div>
          <div className="badge-row" style={{ marginBottom: "0.2rem" }}>
            <h2 style={{ margin: 0, fontSize: "1.1rem" }}>
              Reference Library — <span lang="te">{book.title}</span>
            </h2>
            <HelpTip
              title="Book-Specific Reference Library"
              description="Browse and search previously corrected and approved pages of THIS book in read-only mode so you can verify author spellings, names, and literary conventions without losing your edits."
              whenToUse="Use while proofreading later pages (for example, check page 5 while editing page 35)."
            />
          </div>
          <div className="badge-row">
            <span className="badge">Isolated to This Book</span>
            <span className="badge ok">
              Approved Pages: {library?.approved_pages_count ?? 0}
            </span>
            <span className="badge">
              Manually Corrected: {library?.corrected_pages_count ?? 0}
            </span>
            <span className="badge">
              With Learned Rules: {library?.pages_with_rules_count ?? 0}
            </span>
            <span className="badge">
              With Training Crops: {library?.pages_with_training_samples_count ?? 0}
            </span>
          </div>
        </div>

        {onReturnToProofread && (
          <button type="button" className="btn-compact" onClick={onReturnToProofread}>
            ← Return to Proofreading{returnPageNumber ? ` (Page ${returnPageNumber})` : ""}
          </button>
        )}
      </div>

      {/* Split List + Read-Only Viewer */}
      <div className="reference-layout">
        <section className="reference-list-pane" aria-label="Corrected and approved reference pages">
          <div
            style={{
              padding: "0.75rem",
              borderBottom: "1px solid var(--border)",
              display: "flex",
              flexDirection: "column",
              gap: "0.5rem",
            }}
          >
            <input
              type="search"
              lang="te"
              aria-label="Search corrected Telugu text in this book"
              placeholder="Search corrected Telugu word or phrase…"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />

            <div className="badge-row" role="group" aria-label="Filter reference pages by status">
              {(
                [
                  ["all", "All"],
                  ["approved", "Approved"],
                  ["corrected", "Corrected"],
                  ["has_rules", "Has Rules"],
                  ["has_training", "Training Crops"],
                ] as Array<[ReferenceFilter, string]>
              ).map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  className="btn-compact"
                  aria-pressed={statusFilter === key}
                  onClick={() => setStatusFilter(key)}
                >
                  {label}
                </button>
              ))}
            </div>

            <div style={{ display: "grid", gridTemplateColumns: "110px 1fr", gap: "0.45rem" }}>
              <input
                type="number"
                min={1}
                max={book.page_count}
                aria-label="Filter by page number"
                placeholder="Page #"
                value={pageNumberFilter}
                onChange={(e) => setPageNumberFilter(e.target.value)}
              />
              <select
                aria-label="Filter by correction category"
                value={correctionType}
                onChange={(e) => setCorrectionType(e.target.value)}
              >
                <option value="">All Correction Types</option>
                <option value="glyph_confusion">Glyph Confusion</option>
                <option value="vowel_sign">Vowel Sign</option>
                <option value="conjunct_or_virama">Conjunct / Virama</option>
                <option value="word_boundary">Word Boundary</option>
                <option value="punctuation">Punctuation</option>
              </select>
            </div>
          </div>

          <div className="reference-list-scroll">
            {loadingList ? (
              <p className="hint-text">Searching book references…</p>
            ) : !library || library.items.length === 0 ? (
              <div className="panel-card">
                <p style={{ marginTop: 0 }}>
                  <strong>No matching reference pages yet.</strong>
                </p>
                <p className="hint-text" style={{ marginBottom: 0 }}>
                  {query.trim()
                    ? `No corrected or approved pages in "${book.title}" matched "${query.trim()}".`
                    : "Once you manually correct or approve pages in Proofread, they will appear here as searchable references."}
                </p>
              </div>
            ) : (
              library.items.map((item) => {
                const isSel = item.page_number === selectedPageNum;
                return (
                  <button
                    key={item.page_id}
                    type="button"
                    className={`reference-page-card ${isSel ? "selected" : ""}`.trim()}
                    aria-pressed={isSel}
                    onClick={() => setSelectedPageNum(item.page_number)}
                  >
                    <div
                      className="badge-row"
                      style={{ justifyContent: "space-between", width: "100%" }}
                    >
                      <strong>Page {item.page_number}</strong>
                      <span className={`badge ${item.is_approved ? "ok" : ""}`.trim()}>
                        {formatReviewStatus(item.review_status)}
                      </span>
                    </div>
                    <div className="badge-row">
                      {item.edited_blocks_count > 0 && (
                        <span className="badge">{item.edited_blocks_count} edited</span>
                      )}
                      {item.learned_rules_count > 0 && (
                        <span className="badge">{item.learned_rules_count} rule(s)</span>
                      )}
                      {item.has_training_samples && (
                        <span className="badge ok">{item.training_crops_count} crop(s)</span>
                      )}
                    </div>
                    {item.matched_snippets.length > 0 && (
                      <div className="reference-snippet telugu-text" lang="te">
                        {item.matched_snippets[0].raw_text !==
                        item.matched_snippets[0].corrected_text ? (
                          <>
                            <span className="hint-text">{item.matched_snippets[0].raw_text}</span>
                            {" → "}
                            <strong>{item.matched_snippets[0].corrected_text}</strong>
                          </>
                        ) : (
                          <span>{item.matched_snippets[0].corrected_text}</span>
                        )}
                      </div>
                    )}
                  </button>
                );
              })
            )}
          </div>
        </section>

        <ReferencePageViewer
          detail={pageDetail}
          loading={loadingDetail}
          onOpenForEditing={onOpenPageForEditing}
          onRulePromoted={() => {
            void loadLibrary();
            if (selectedPageNum !== null) {
              void loadDetail(selectedPageNum);
            }
          }}
          onStatusBanner={onStatusBanner}
        />
      </div>
    </div>
  );
}
