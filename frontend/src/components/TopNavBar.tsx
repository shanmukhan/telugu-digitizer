import { useEffect, useId, useRef, useState } from "react";
import type { BookOCRRunSummary, BookSummary } from "../types/api";
import {
  buildRunTelemetry,
  computeBookOcrCoverage,
  formatEngineLabel,
  formatProcessingState,
} from "../utils/formatters";
import type { TeluguFontPreference, ThemePreference } from "../utils/theme";

export type WorkspaceView = "review" | "references" | "dictionary" | "memory" | "export";

interface TopNavBarProps {
  books: BookSummary[];
  selectedBook: BookSummary | null;
  runs: BookOCRRunSummary[];
  activeView: WorkspaceView;
  keyboardOpen: boolean;
  focusMode?: boolean;
  themePreference?: ThemePreference;
  teluguFont?: TeluguFontPreference;
  onSelectBook: (bookId: string) => void;
  onSelectView: (view: WorkspaceView) => void;
  onOpenImport: () => void;
  onOpenManageBooks?: () => void;
  onOpenSwitchBook?: () => void;
  onOpenOcrDrawer: () => void;
  onToggleKeyboard: () => void;
  onToggleFocusMode?: () => void;
  onChangeTheme?: (pref: ThemePreference) => void;
  onChangeTeluguFont?: (font: TeluguFontPreference) => void;
  onOpenShortcuts: () => void;
  onOpenHelpCenter?: () => void;
}

const VIEW_TABS: Array<{ key: WorkspaceView; label: string; shortLabel?: string }> = [
  { key: "review", label: "Proofread" },
  { key: "references", label: "Reference Library", shortLabel: "References" },
  { key: "dictionary", label: "Dictionary" },
  { key: "memory", label: "Learning & Memory", shortLabel: "Learning" },
  { key: "export", label: "Export" },
];

export function TopNavBar({
  books,
  selectedBook,
  runs,
  activeView,
  keyboardOpen,
  focusMode = false,
  themePreference = "system",
  teluguFont = "serif",
  onSelectBook,
  onSelectView,
  onOpenImport,
  onOpenManageBooks,
  onOpenSwitchBook,
  onOpenOcrDrawer,
  onToggleKeyboard,
  onToggleFocusMode,
  onChangeTheme,
  onChangeTeluguFont,
  onOpenShortcuts,
  onOpenHelpCenter,
}: TopNavBarProps) {
  const [bookMenuOpen, setBookMenuOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [bookFilter, setBookFilter] = useState("");
  const menuWrapRef = useRef<HTMLDivElement>(null);
  const settingsWrapRef = useRef<HTMLDivElement>(null);
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const menuId = useId();
  const settingsId = useId();

  useEffect(() => {
    if (!bookMenuOpen && !settingsOpen) return;
    function onDocPointerDown(e: MouseEvent) {
      if (bookMenuOpen && menuWrapRef.current && !menuWrapRef.current.contains(e.target as Node)) {
        setBookMenuOpen(false);
      }
      if (
        settingsOpen &&
        settingsWrapRef.current &&
        !settingsWrapRef.current.contains(e.target as Node)
      ) {
        setSettingsOpen(false);
      }
    }
    function onDocKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        setBookMenuOpen(false);
        setSettingsOpen(false);
      }
    }
    document.addEventListener("mousedown", onDocPointerDown);
    document.addEventListener("keydown", onDocKeyDown);
    return () => {
      document.removeEventListener("mousedown", onDocPointerDown);
      document.removeEventListener("keydown", onDocKeyDown);
    };
  }, [bookMenuOpen, settingsOpen]);

  const filteredBooks = bookFilter.trim()
    ? books.filter(
        (b) =>
          b.title.toLowerCase().includes(bookFilter.trim().toLowerCase()) ||
          (b.author ?? "").toLowerCase().includes(bookFilter.trim().toLowerCase()),
      )
    : books;

  // Derive concise live OCR pill status (only prominent when OCR is active or needs attention)
  const running = runs.find((r) => r.status === "running");
  const queued = runs.find((r) => r.status === "queued");
  const partialOrFailed = runs.filter((r) => r.status === "partial" || r.status === "failed");
  const coverage = selectedBook ? computeBookOcrCoverage(selectedBook, runs) : null;
  const needsScanOcr = selectedBook
    ? selectedBook.scanned_pages_count + selectedBook.mixed_pages_count > 0
    : false;

  let ocrTone: "neutral" | "active" | "ready" | "warn" = "neutral";
  let ocrLabel = "OCR";
  if (selectedBook) {
    if (running) {
      const tel = buildRunTelemetry(running, selectedBook, Date.now());
      ocrTone = "active";
      ocrLabel =
        tel.total > 0
          ? `OCR ${tel.percent}% (${tel.completed}/${tel.total})`
          : `OCR ${formatEngineLabel(running.engine)}`;
    } else if (queued) {
      ocrTone = "active";
      ocrLabel = `Queued · ${formatEngineLabel(queued.engine)}`;
    } else if (!needsScanOcr) {
      ocrTone = "ready";
      ocrLabel = "Digital PDF";
    } else if (coverage?.isFullyCovered) {
      ocrTone = "ready";
      ocrLabel = "OCR Ready";
    } else if (coverage?.isPartialCoverage) {
      ocrTone = "warn";
      ocrLabel = `OCR ${coverage.coveredPagesCount}/${coverage.totalPages}p`;
    } else if (partialOrFailed.length > 0) {
      ocrTone = "warn";
      ocrLabel = "Resume OCR";
    } else {
      ocrTone = "warn";
      ocrLabel = "Run OCR";
    }
  }

  function handleTabKeyDown(e: React.KeyboardEvent<HTMLDivElement>) {
    const enabledTabs = VIEW_TABS.filter(
      (t) => !((t.key === "export" || t.key === "references") && !selectedBook),
    );
    const currentIdx = enabledTabs.findIndex((t) => t.key === activeView);
    if (currentIdx === -1) return;

    let nextIdx: number | null = null;
    if (e.key === "ArrowRight") {
      nextIdx = (currentIdx + 1) % enabledTabs.length;
    } else if (e.key === "ArrowLeft") {
      nextIdx = (currentIdx - 1 + enabledTabs.length) % enabledTabs.length;
    } else if (e.key === "Home") {
      nextIdx = 0;
    } else if (e.key === "End") {
      nextIdx = enabledTabs.length - 1;
    }
    if (nextIdx === null) return;
    e.preventDefault();
    const targetTab = enabledTabs[nextIdx];
    onSelectView(targetTab.key);
    const fullIdx = VIEW_TABS.findIndex((t) => t.key === targetTab.key);
    tabRefs.current[fullIdx]?.focus();
  }

  return (
    <header className="topbar">
      <div className="topbar-left">
        <div className="brand-compact">
          <div className="brand-mark-sm" aria-hidden="true">
            <span lang="te">తె</span>
          </div>
          <h1 className="topbar-title">Telugu Digitizer</h1>
        </div>

        <span className="topbar-divider" aria-hidden="true" />

        <div ref={menuWrapRef} className="book-switcher-wrap">
          {books.length > 0 ? (
            <>
              <button
                type="button"
                className="book-switcher-trigger"
                aria-haspopup="menu"
                aria-expanded={bookMenuOpen}
                aria-controls={menuId}
                title={
                  selectedBook
                    ? `${selectedBook.title} (${selectedBook.page_count} pages)`
                    : "Select book"
                }
                onClick={() => setBookMenuOpen((v) => !v)}
              >
                <span className="book-switcher-title" lang="te">
                  {selectedBook ? selectedBook.title : "Select Book"}
                </span>
                {selectedBook && (
                  <span className="book-switcher-meta">{selectedBook.page_count}p</span>
                )}
                <span className="book-switcher-caret" aria-hidden="true">
                  ▾
                </span>
              </button>

              {bookMenuOpen && (
                <div id={menuId} className="book-switcher-menu" role="menu" aria-label="Books library">
                  <div className="book-switcher-menu-head">
                    <strong>Books ({books.length})</strong>
                    <div className="badge-row">
                      {onOpenManageBooks && (
                        <button
                          type="button"
                          className="btn-compact"
                          onClick={() => {
                            setBookMenuOpen(false);
                            onOpenManageBooks();
                          }}
                        >
                          Manage Books
                        </button>
                      )}
                      <button
                        type="button"
                        className="primary btn-compact"
                        onClick={() => {
                          setBookMenuOpen(false);
                          onOpenImport();
                        }}
                      >
                        ＋ New Book
                      </button>
                    </div>
                  </div>
                  {books.length > 4 && (
                    <input
                      type="search"
                      lang="te"
                      className="book-switcher-search"
                      aria-label="Filter books"
                      placeholder="Search by title or author…"
                      value={bookFilter}
                      onChange={(e) => setBookFilter(e.target.value)}
                    />
                  )}
                  <ul className="book-switcher-list" role="none">
                    {filteredBooks.map((book) => {
                      const isSel = book.book_id === selectedBook?.book_id;
                      return (
                        <li key={book.book_id} role="none">
                          <button
                            type="button"
                            role="menuitemradio"
                            aria-checked={isSel}
                            className={`book-switcher-item ${isSel ? "selected" : ""}`.trim()}
                            onClick={() => {
                              onSelectBook(book.book_id);
                              setBookMenuOpen(false);
                              setBookFilter("");
                            }}
                          >
                            <span className="book-switcher-item-title" lang="te">
                              {isSel ? "✓ " : ""}
                              {book.title}
                            </span>
                            <span className="hint-text">
                              {book.page_count}p · {formatProcessingState(book.processing_state)}
                              {typeof book.approved_pages_count === "number" &&
                              book.approved_pages_count > 0
                                ? ` · ${book.approved_pages_count}/${book.page_count} approved`
                                : ""}
                            </span>
                          </button>
                        </li>
                      );
                    })}
                    {filteredBooks.length === 0 && (
                      <li className="hint-text" style={{ padding: "0.5rem" }}>
                        No books match &ldquo;{bookFilter}&rdquo;.
                      </li>
                    )}
                  </ul>
                  {selectedBook && onOpenSwitchBook && (
                    <div
                      style={{
                        borderTop: "1px solid var(--border)",
                        marginTop: "0.4rem",
                        paddingTop: "0.4rem",
                        display: "flex",
                        justifyContent: "space-between",
                        gap: "0.4rem",
                      }}
                    >
                      <button
                        type="button"
                        className="btn-compact"
                        style={{ width: "100%" }}
                        onClick={() => {
                          setBookMenuOpen(false);
                          onOpenSwitchBook();
                        }}
                      >
                        ⇄ Pause &amp; Switch Book…
                      </button>
                    </div>
                  )}
                </div>
              )}
            </>
          ) : null}
        </div>

        <button
          type="button"
          className="primary btn-compact"
          title="Upload a new scanned Telugu PDF book"
          onClick={onOpenImport}
        >
          ＋ New Book
        </button>
      </div>

      <nav
        className="topbar-tabs"
        role="tablist"
        aria-label="Workspace views"
        onKeyDown={handleTabKeyDown}
      >
        {VIEW_TABS.map((tab, idx) => {
          const isSelected = activeView === tab.key;
          const isDisabled = (tab.key === "export" || tab.key === "references") && !selectedBook;
          return (
            <button
              key={tab.key}
              ref={(el) => {
                tabRefs.current[idx] = el;
              }}
              type="button"
              role="tab"
              aria-selected={isSelected}
              tabIndex={isSelected ? 0 : -1}
              disabled={isDisabled}
              className={`topbar-tab-btn ${isSelected ? "active" : ""}`.trim()}
              onClick={() => onSelectView(tab.key)}
            >
              <span>{tab.label}</span>
            </button>
          );
        })}
      </nav>

      <div className="topbar-right">
        {selectedBook && (
          <button
            type="button"
            className={`ocr-pill-btn ${ocrTone}`}
            title="Configure, run, or monitor OCR engines for this book"
            onClick={onOpenOcrDrawer}
          >
            {ocrTone === "active" && <span className="status-dot pulse" aria-hidden="true" />}
            {ocrTone === "ready" && <span aria-hidden="true">✓</span>}
            {ocrTone === "warn" && <span aria-hidden="true">⚙</span>}
            <span>{ocrLabel}</span>
          </button>
        )}

        {focusMode && onToggleFocusMode && (
          <button
            type="button"
            className="btn-compact focus-mode-pill"
            onClick={onToggleFocusMode}
            title="Exit distraction-free Focus Mode"
          >
            Exit Focus
          </button>
        )}

        <div ref={settingsWrapRef} className="popover-menu-wrap">
          <button
            type="button"
            className="btn-compact icon-label-btn"
            aria-haspopup="dialog"
            aria-expanded={settingsOpen}
            aria-controls={settingsOpen ? settingsId : undefined}
            aria-label="Studio display settings"
            title="Theme, Telugu typography, keyboard, and focus mode"
            onClick={() => setSettingsOpen((v) => !v)}
          >
            <span aria-hidden="true">⚙</span>
            <span className="hide-sm">Settings</span>
          </button>

          {settingsOpen && (
            <div id={settingsId} className="popover-menu-panel" role="dialog" aria-label="Studio settings">
              {onChangeTheme && (
                <div className="popover-menu-section">
                  <span className="popover-menu-heading">Theme</span>
                  <div className="segmented-control" role="group" aria-label="Color theme">
                    {(["system", "light", "dark"] as ThemePreference[]).map((mode) => (
                      <button
                        key={mode}
                        type="button"
                        className="btn-compact"
                        style={{ flex: 1 }}
                        aria-pressed={themePreference === mode}
                        onClick={() => onChangeTheme(mode)}
                      >
                        {mode === "system" ? "System" : mode === "light" ? "Light" : "Dark"}
                      </button>
                    ))}
                  </div>
                </div>
              )}

              {onChangeTeluguFont && (
                <div className="popover-menu-section">
                  <span className="popover-menu-heading">Telugu Typography</span>
                  <div className="segmented-control" role="group" aria-label="Telugu font family">
                    <button
                      type="button"
                      className="btn-compact"
                      style={{ flex: 1 }}
                      aria-pressed={teluguFont === "serif"}
                      onClick={() => onChangeTeluguFont("serif")}
                    >
                      Noto Serif
                    </button>
                    <button
                      type="button"
                      className="btn-compact"
                      style={{ flex: 1 }}
                      aria-pressed={teluguFont === "sans"}
                      onClick={() => onChangeTeluguFont("sans")}
                    >
                      Noto Sans
                    </button>
                  </div>
                </div>
              )}

              <div className="popover-menu-section">
                <span className="popover-menu-heading">Workspace Tools</span>
                <button
                  type="button"
                  className="popover-menu-item"
                  aria-pressed={keyboardOpen}
                  onClick={() => {
                    onToggleKeyboard();
                    setSettingsOpen(false);
                  }}
                >
                  <span>⌨ Telugu Keyboard</span>
                  <span className="hint-text">{keyboardOpen ? "On" : "Off"}</span>
                </button>
                {onToggleFocusMode && (
                  <button
                    type="button"
                    className="popover-menu-item"
                    aria-pressed={focusMode}
                    onClick={() => {
                      onToggleFocusMode();
                      setSettingsOpen(false);
                    }}
                  >
                    <span>Distraction-Free Focus</span>
                    <span className="hint-text">{focusMode ? "On" : "Off"}</span>
                  </button>
                )}
                {onOpenManageBooks && (
                  <button
                    type="button"
                    className="popover-menu-item"
                    onClick={() => {
                      setSettingsOpen(false);
                      onOpenManageBooks();
                    }}
                  >
                    <span>Manage Books ({books.length})</span>
                    <span className="hint-text">→</span>
                  </button>
                )}
                <button
                  type="button"
                  className="popover-menu-item"
                  onClick={() => {
                    setSettingsOpen(false);
                    onOpenShortcuts();
                  }}
                >
                  <span>Keyboard Shortcuts</span>
                  <span className="hint-text">Ctrl+/</span>
                </button>
              </div>
            </div>
          )}
        </div>

        <button
          type="button"
          className="btn-compact icon-label-btn"
          aria-label="Help center and keyboard shortcuts"
          title="Help Center, workflow guides, and keyboard shortcuts (?)"
          onClick={() => (onOpenHelpCenter ? onOpenHelpCenter() : onOpenShortcuts())}
        >
          <span aria-hidden="true">?</span>
          <span className="hide-sm">Help</span>
        </button>
      </div>
    </header>
  );
}
