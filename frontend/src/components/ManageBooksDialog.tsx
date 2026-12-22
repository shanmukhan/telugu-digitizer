import { useEffect, useMemo, useState } from "react";
import type { BookSummary } from "../types/api";
import { formatProcessingState } from "../utils/formatters";
import { DeleteConfirmDialog } from "./DeleteConfirmDialog";

interface ManageBooksDialogProps {
  open: boolean;
  books: BookSummary[];
  selectedBookId: string | null;
  onClose: () => void;
  onOpenNewBook: () => void;
  onSelectBook: (bookId: string) => void;
  onDeleteBook: (bookId: string) => Promise<void>;
}

type BookSortKey = "updated" | "title" | "pages" | "approval";

export function ManageBooksDialog({
  open,
  books,
  selectedBookId,
  onClose,
  onOpenNewBook,
  onSelectBook,
  onDeleteBook,
}: ManageBooksDialogProps) {
  const [search, setSearch] = useState("");
  const [sortBy, setSortBy] = useState<BookSortKey>("updated");
  const [pendingDelete, setPendingDelete] = useState<BookSummary | null>(null);

  useEffect(() => {
    if (!open) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape" && !pendingDelete) onClose();
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [open, pendingDelete, onClose]);

  const visibleBooks = useMemo(() => {
    const q = search.trim().toLowerCase();
    const filtered = q
      ? books.filter(
          (b) =>
            b.title.toLowerCase().includes(q) ||
            (b.author ?? "").toLowerCase().includes(q) ||
            (b.subject ?? "").toLowerCase().includes(q),
        )
      : [...books];

    filtered.sort((a, b) => {
      if (sortBy === "title") return a.title.localeCompare(b.title);
      if (sortBy === "pages") return b.page_count - a.page_count;
      if (sortBy === "approval") {
        const ra = a.page_count > 0 ? (a.approved_pages_count ?? 0) / a.page_count : 0;
        const rb = b.page_count > 0 ? (b.approved_pages_count ?? 0) / b.page_count : 0;
        return rb - ra;
      }
      return Date.parse(b.updated_at) - Date.parse(a.updated_at);
    });
    return filtered;
  }, [books, search, sortBy]);

  if (!open) return null;

  return (
    <>
      <div
        className="modal-backdrop"
        role="dialog"
        aria-modal="true"
        aria-labelledby="manage-books-title"
        onClick={(e) => {
          if (e.target === e.currentTarget && !pendingDelete) onClose();
        }}
      >
        <div className="modal-dialog wide-modal">
          <div className="modal-header">
            <div>
              <h2 id="manage-books-title" style={{ margin: 0 }}>
                Manage Books ({books.length})
              </h2>
              <p className="hint-text" style={{ margin: "0.2rem 0 0" }}>
                Each book keeps its own isolated OCR runs, manual edits, reference library, and book-specific learning.
              </p>
            </div>
            <div className="badge-row">
              <button
                type="button"
                className="primary btn-compact"
                onClick={() => {
                  onClose();
                  onOpenNewBook();
                }}
              >
                ＋ New Book
              </button>
              <button type="button" className="btn-compact" onClick={onClose}>
                ✕
              </button>
            </div>
          </div>

          <div className="modal-body" style={{ display: "flex", flexDirection: "column", gap: "0.8rem" }}>
            <div style={{ display: "flex", flexWrap: "wrap", gap: "0.6rem" }}>
              <input
                type="search"
                lang="te"
                aria-label="Search books by title, author, or subject"
                placeholder="Search books by title, author, or subject…"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                style={{ flex: "1 1 240px" }}
              />
              <select
                aria-label="Sort books"
                value={sortBy}
                onChange={(e) => setSortBy(e.target.value as BookSortKey)}
              >
                <option value="updated">Sort: Last Modified</option>
                <option value="title">Sort: Title (A–Z)</option>
                <option value="pages">Sort: Most Pages</option>
                <option value="approval">Sort: Highest Proofreading %</option>
              </select>
            </div>

            {visibleBooks.length === 0 ? (
              <div className="panel-card">
                <p className="hint-text" style={{ margin: 0 }}>
                  {books.length === 0
                    ? "No books uploaded yet. Click New Book to import your first scanned Telugu PDF."
                    : `No books matched "${search}".`}
                </p>
              </div>
            ) : (
              <div className="manage-books-grid">
                {visibleBooks.map((book) => {
                  const isActive = book.book_id === selectedBookId;
                  const ocrCount = Math.min(book.page_count, book.ocr_covered_pages_count ?? 0);
                  const appCount = Math.min(book.page_count, book.approved_pages_count ?? 0);
                  const flaggedCount = book.flagged_pages_count ?? 0;
                  const updatedLabel = new Date(book.updated_at).toLocaleDateString();

                  return (
                    <article
                      key={book.book_id}
                      className={`manage-book-card ${isActive ? "active-book" : ""}`.trim()}
                    >
                      <div style={{ display: "flex", justifyContent: "space-between", gap: "0.5rem" }}>
                        <div>
                          <h3 style={{ margin: 0, fontSize: "1rem" }} lang="te">
                            {book.title}
                          </h3>
                          <div className="hint-text">
                            {book.author ? <span lang="te">{book.author}</span> : "Author unspecified"}
                            {book.publication_year ? ` · ${book.publication_year}` : ""}
                            {book.subject ? ` · ${book.subject}` : ""}
                          </div>
                        </div>
                        <span className={`badge ${isActive ? "ok" : ""}`.trim()}>
                          {isActive ? "Active" : formatProcessingState(book.processing_state)}
                        </span>
                      </div>

                      <div style={{ display: "flex", flexDirection: "column", gap: "0.35rem" }}>
                        <div className="dual-progress-metric" style={{ justifyContent: "space-between" }}>
                          <span>
                            OCR Processing: <strong>{ocrCount} / {book.page_count}</strong>
                          </span>
                          <progress
                            className="dual-progress-bar ocr-bar"
                            max={Math.max(1, book.page_count)}
                            value={ocrCount}
                            aria-label={`OCR progress for ${book.title}`}
                          />
                        </div>
                        <div className="dual-progress-metric" style={{ justifyContent: "space-between" }}>
                          <span>
                            Proofreading: <strong>{appCount} / {book.page_count}</strong> approved
                          </span>
                          <progress
                            className="dual-progress-bar"
                            max={Math.max(1, book.page_count)}
                            value={appCount}
                            aria-label={`Proofreading progress for ${book.title}`}
                          />
                        </div>
                      </div>

                      <div className="badge-row" style={{ justifyContent: "space-between" }}>
                        <span className="hint-text">
                          Updated {updatedLabel}
                          {flaggedCount > 0 ? ` · ⚑ ${flaggedCount} flagged` : ""}
                        </span>
                        <div className="badge-row">
                          <button
                            type="button"
                            className={isActive ? "btn-compact" : "primary btn-compact"}
                            onClick={() => {
                              onSelectBook(book.book_id);
                              onClose();
                            }}
                          >
                            {isActive ? "Resume" : "Open Book"}
                          </button>
                          <button
                            type="button"
                            className="danger btn-compact"
                            title="Delete book and all its stored pages, OCR runs, and book-only memory"
                            onClick={() => setPendingDelete(book)}
                          >
                            Delete
                          </button>
                        </div>
                      </div>
                    </article>
                  );
                })}
              </div>
            )}
          </div>
        </div>
      </div>

      <DeleteConfirmDialog
        open={Boolean(pendingDelete)}
        bookTitle={pendingDelete?.title ?? ""}
        onCancel={() => setPendingDelete(null)}
        onConfirm={() => {
          if (!pendingDelete) return;
          const targetId = pendingDelete.book_id;
          setPendingDelete(null);
          void onDeleteBook(targetId);
        }}
      />
    </>
  );
}
