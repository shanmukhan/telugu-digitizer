import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type {
  BookCalibrationStatus,
  BookSummary,
  PageReprocessCompareResponse,
  PageReviewPayload,
  ReferenceLibraryResponse,
  ReferencePageDetailResponse,
} from "../types/api";
import { applyTeluguFontPreference, applyThemePreference, readStoredTheme } from "../utils/theme";
import { HelpCenterDialog } from "./HelpCenterDialog";
import { ManageBooksDialog } from "./ManageBooksDialog";
import { NewBookWizardDialog } from "./NewBookWizardDialog";
import { OnboardingWalkthrough } from "./OnboardingWalkthrough";
import { ReferenceLibraryPanel } from "./ReferenceLibraryPanel";
import { ReprocessCompareDialog } from "./ReprocessCompareDialog";
import { ReprocessPageDialog } from "./ReprocessPageDialog";
import { ReviewEditorPanel } from "./ReviewEditorPanel";

vi.mock("../api/client", async () => {
  const actual = await vi.importActual<typeof import("../api/client")>("../api/client");
  return {
    ...actual,
    listBookReferences: vi.fn(),
    getBookReferencePage: vi.fn(),
    promoteReferenceCorrection: vi.fn(),
  };
});

import * as apiClient from "../api/client";

function makeBook(overrides: Partial<BookSummary> = {}): BookSummary {
  return {
    book_id: "book-redesign-1",
    title: "అమరావతి కథలు",
    author: "సత్యం శంకరమంచి",
    publisher: null,
    publication_year: 1978,
    subject: "Short Stories",
    description: "Classic Telugu anthology",
    language_code: "te",
    orthography_profile: "modern_vyavaharika",
    original_filename: "amaravati.pdf",
    source_sha256: "deadbeef",
    page_count: 406,
    rights_status: "unknown",
    training_consent: false,
    processing_state: "review_in_progress",
    approved_pages_count: 10,
    flagged_pages_count: 2,
    ocr_covered_pages_count: 405,
    created_at: "2026-12-01T00:00:00Z",
    updated_at: "2026-12-20T00:00:00Z",
    scanned_pages_count: 406,
    digital_text_pages_count: 0,
    mixed_pages_count: 0,
    ...overrides,
  };
}

function makeReview(overrides: Partial<PageReviewPayload> = {}): PageReviewPayload {
  return {
    book_id: "book-redesign-1",
    book_title: "అమరావతి కథలు",
    page_id: "page-35",
    page_number: 35,
    page_count: 406,
    page_kind: "scanned_image",
    width_px: 1000,
    height_px: 1500,
    render_dpi: 300,
    review_status: "approved",
    digital_text_content: null,
    available_runs: [],
    primary_run_id: "run-1",
    primary_engine: "paddleocr",
    primary_model_id: "PP-OCRv5",
    comparator_run_id: null,
    comparator_engine: null,
    blocks: [
      {
        block_id: "blk-35-1",
        block_index: 0,
        reading_order: 0,
        block_type: "text_line",
        block_role: "paragraph",
        raw_text: "తెలుగు పస్తకం",
        normalized_text: "తెలుగు పస్తకం",
        current_text: "తెలుగు పుస్తకం",
        is_edited: true,
        latest_action: "corrected",
        confidence: 0.91,
        low_confidence_flag: false,
        disagreement_flag: false,
        short_or_empty_flag: false,
        comparator_text: null,
        polygon: null,
        bbox: null,
        suggestions: [],
        edit_history: [],
      },
    ],
    page_reprocess_candidates: [],
    ...overrides,
  };
}

describe("Reference Library workflow", () => {
  it("lists corrected/approved pages, displays real training status, promotes rules, and opens for editing", async () => {
    const libResp: ReferenceLibraryResponse = {
      book_id: "book-redesign-1",
      book_title: "అమరావతి కథలు",
      total_count: 1,
      approved_pages_count: 1,
      corrected_pages_count: 1,
      pages_with_rules_count: 1,
      pages_with_training_samples_count: 0,
      items: [
        {
          page_id: "p5",
          page_number: 5,
          page_kind: "scanned_image",
          review_status: "approved",
          is_approved: true,
          edited_blocks_count: 1,
          approved_blocks_count: 1,
          learned_rules_count: 1,
          training_crops_count: 0,
          has_training_samples: false,
          correction_types: ["vowel_sign"],
          matched_snippets: [
            {
              block_index: 0,
              raw_text: "తెలుగు పస్తకం",
              corrected_text: "తెలుగు పుస్తకం",
              source: "correction",
            },
          ],
          last_edited_at: "2026-12-20T00:00:00Z",
        },
      ],
    };
    const detailResp: ReferencePageDetailResponse = {
      book_id: "book-redesign-1",
      book_title: "అమరావతి కథలు",
      page_id: "p5",
      page_number: 5,
      page_count: 406,
      page_kind: "scanned_image",
      width_px: 1000,
      height_px: 1500,
      review_status: "approved",
      primary_run_id: "run-1",
      primary_engine: "paddleocr",
      primary_model_id: "PP-OCRv5",
      digital_text_content: null,
      edited_blocks_count: 1,
      training_crops_count: 0,
      has_training_samples: false,
      blocks: [
        {
          block_id: "b5-1",
          block_index: 0,
          block_role: "paragraph",
          raw_text: "తెలుగు పస్తకం",
          current_text: "తెలుగు పుస్తకం",
          is_edited: true,
          latest_action: "corrected",
          confidence: 0.9,
          auto_applied_flag: false,
          auto_applied_rules: [],
          has_training_sample: false,
          edit_history: [],
        },
      ],
      learned_rules: [],
    };
    vi.mocked(apiClient.listBookReferences).mockResolvedValue(libResp);
    vi.mocked(apiClient.getBookReferencePage).mockResolvedValue(detailResp);
    vi.mocked(apiClient.promoteReferenceCorrection).mockResolvedValue({
      correction_id: "cm-new",
      language_code: "te",
      incorrect_text: "తెలుగు పస్తకం",
      corrected_text: "తెలుగు పుస్తకం",
      left_context: null,
      right_context: null,
      correction_type: null,
      scope: "book_only",
      book_id: "book-redesign-1",
      source_ocr_block_id: "b5-1",
      status: "active",
      approved_count: 1,
      rejected_count: 0,
      created_at: "2026-12-20T00:00:00Z",
      updated_at: "2026-12-20T00:00:00Z",
    });

    const onOpenForEdit = vi.fn();
    render(
      <ReferenceLibraryPanel
        book={makeBook()}
        returnPageNumber={35}
        onOpenPageForEditing={onOpenForEdit}
        onReturnToProofread={vi.fn()}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText("Read-Only Reference")).toBeInTheDocument();
      expect(screen.getByText("No Visual Training Crops")).toBeInTheDocument();
    });

    // Promote correction to Book Memory explicitly
    fireEvent.click(screen.getByRole("button", { name: "Promote to Book Memory" }));
    fireEvent.click(screen.getByRole("button", { name: "Save Rule" }));
    await waitFor(() => {
      expect(apiClient.promoteReferenceCorrection).toHaveBeenCalledWith(
        "book-redesign-1",
        expect.objectContaining({
          scope: "book_only",
          source_page_number: 5,
        }),
      );
    });

    fireEvent.click(screen.getByRole("button", { name: "Open Page 5 for Editing" }));
    expect(onOpenForEdit).toHaveBeenCalledWith(5);
  });
});

describe("Single-Page Reprocess OCR Dialog & Comparison", () => {
  it("exposes genuinely supported book learning options defaulted ON and warns on approved pages", async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    const cal: BookCalibrationStatus = {
      book_id: "book-redesign-1",
      page_count: 406,
      processing_state: "review_in_progress",
      calibration_start_page: 1,
      calibration_page_count: 5,
      calibration_range_end: 5,
      book_end_page: 406,
      skipped_front_pages_count: 0,
      remaining_start_page: null,
      remaining_end_page: null,
      remaining_pages_count: 0,
      calibration_pages_ocred: 5,
      calibration_pages_approved: 5,
      calibration_completed_at: "2026-12-10T00:00:00Z",
      learned_word_rules_count: 12,
      learned_char_patterns: [{ from_seq: "బ", to_seq: "భ", occurrences: 3, examples: [] }],
      conflicting_rules_count: 0,
      auto_applied_blocks_count: 4,
      approved_reference_pages_count: 10,
      book_vocab_size: 420,
    };

    render(
      <ReprocessPageDialog
        open
        review={makeReview()}
        calibration={cal}
        capabilities={null}
        busy={false}
        onClose={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    expect(screen.getByText(/Existing work is protected/i)).toBeInTheDocument();
    expect(screen.getByText(/12/)).toBeInTheDocument();
    expect(screen.getByText(/420/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Run OCR on Page 35" }));
    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({
          applyBookRules: true,
          useBookVocabContext: true,
          applyCharPatterns: true,
        }),
      );
    });
  });

  it("renders side-by-side comparison and supports Accept, Reject, and Restore Previous Version", async () => {
    const onDecision = vi.fn().mockResolvedValue(undefined);
    const cmp: PageReprocessCompareResponse = {
      book_id: "book-redesign-1",
      page_number: 35,
      page_review_status: "approved",
      is_page_approved: true,
      has_manual_edits: true,
      candidate_run_id: "cand-1",
      candidate_status: "pending_review",
      run_status: "completed",
      error_summary: null,
      candidate_engine: "paddleocr",
      candidate_model_id: "PP-OCRv5",
      previous_primary_run_id: "run-1",
      previous_engine: "paddleocr",
      previous_raw_text: "తెలుగు పస్తకం",
      previous_current_text: "తెలుగు పుస్తకం",
      candidate_raw_text: "తెలుగు పస్తకం",
      candidate_learned_text: "తెలుగు పుస్తకం కొత్త",
      applied_rules_count: 1,
      applied_rules: [
        {
          correction_id: "cm-1",
          original: "పస్తకం",
          replacement: "పుస్తకం",
          scope: "book_only",
          unit_type: "word",
          context_match: "book_word",
          confidence: 0.94,
          reason: "Book calibration rule",
        },
      ],
      previous_line_count: 1,
      candidate_line_count: 1,
      changed_lines_count: 1,
      text_changed_vs_current: true,
      text_changed_vs_previous_raw: true,
      line_diffs: [
        {
          line_number: 1,
          previous_raw_text: "తెలుగు పస్తకం",
          previous_current_text: "తెలుగు పుస్తకం",
          candidate_raw_text: "తెలుగు పస్తకం",
          candidate_text: "తెలుగు పుస్తకం కొత్త",
          changed: true,
          applied_rules: [],
        },
      ],
      config: {},
    };

    const { rerender } = render(
      <ReprocessCompareDialog
        open
        comparison={cmp}
        loading={false}
        busyDecision={false}
        onClose={vi.fn()}
        onDecision={onDecision}
      />,
    );

    expect(screen.getByText(/Book-Specific Learning Rules Applied \(1\)/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Accept New OCR" }));
    expect(onDecision).toHaveBeenCalledWith("accept");

    rerender(
      <ReprocessCompareDialog
        open
        comparison={{ ...cmp, candidate_status: "accepted" }}
        loading={false}
        busyDecision={false}
        onClose={vi.fn()}
        onDecision={onDecision}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /Restore Previous Version/i }));
    expect(onDecision).toHaveBeenCalledWith("restore_previous");
  });
});

describe("New Book Wizard, Manage Books, Help Center, Onboarding, and Theme", () => {
  it("guides user through 4-step New Book Wizard with metadata and processing plan", async () => {
    const onCreateBook = vi.fn().mockResolvedValue(undefined);
    render(
      <NewBookWizardDialog
        open
        busy={false}
        capabilities={null}
        onClose={vi.fn()}
        onCreateBook={onCreateBook}
      />,
    );

    const fileInput = screen.getByLabelText("Choose PDF file");
    const pdfFile = new File(["%PDF-1.7\n"], "kavyam.pdf", { type: "application/pdf" });
    fireEvent.change(fileInput, { target: { files: [pdfFile] } });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Next →" })).toBeEnabled();
    });
    fireEvent.click(screen.getByRole("button", { name: "Next →" }));

    // Step 2: Book details
    fireEvent.change(screen.getByPlaceholderText(/Author name/i), { target: { value: "తిక్కన" } });
    fireEvent.change(screen.getByPlaceholderText(/Literature, Poetry/i), {
      target: { value: "Poetry" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Next →" }));

    // Step 3: Processing preferences
    fireEvent.click(screen.getByRole("button", { name: "Next →" }));

    // Step 4: Create Book
    fireEvent.click(screen.getByRole("button", { name: "Create Book" }));
    await waitFor(() => {
      expect(onCreateBook).toHaveBeenCalledTimes(1);
    });
    const [fd, plan] = onCreateBook.mock.calls[0];
    expect((fd as FormData).get("author")).toBe("తిక్కన");
    expect((fd as FormData).get("subject")).toBe("Poetry");
    expect(plan.action).toBe("calibrate_5");
  });

  it("renders Manage Books with dual OCR & Proofreading progress bars and search", () => {
    const onSelectBook = vi.fn();
    render(
      <ManageBooksDialog
        open
        books={[makeBook(), makeBook({ book_id: "b2", title: "వేమన పద్యాలు", page_count: 80 })]}
        selectedBookId="book-redesign-1"
        onClose={vi.fn()}
        onOpenNewBook={vi.fn()}
        onSelectBook={onSelectBook}
        onDeleteBook={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    expect(screen.getByText(/405 \/ 406/)).toBeInTheDocument();
    expect(screen.getByText(/10 \/ 406/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/Search books/i), { target: { value: "వేమన" } });
    expect(screen.queryByText("అమరావతి కథలు")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Open Book" }));
    expect(onSelectBook).toHaveBeenCalledWith("b2");
  });

  it("renders 10-topic Help Center, dismissible Onboarding, Ctrl+S draft saving, and Light/Dark theme persistence", async () => {
    const onDismiss = vi.fn();
    render(
      <>
        <OnboardingWalkthrough visible onDismiss={onDismiss} onOpenHelp={vi.fn()} />
        <HelpCenterDialog open onClose={vi.fn()} onReplayOnboarding={vi.fn()} />
      </>,
    );

    expect(screen.getByText(/7-Step Proofreading Workflow/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "8. Rerun OCR on One Page" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Got It" }));
    expect(onDismiss).toHaveBeenCalledTimes(1);

    // Theme switching updates <meta name="color-scheme"> and localStorage
    applyThemePreference("dark");
    expect(readStoredTheme()).toBe("dark");
    expect(document.documentElement.dataset.theme).toBe("dark");
    applyTeluguFontPreference("sans");
    expect(document.documentElement.dataset.teluguFont).toBe("sans");
    applyThemePreference("system");

    // Ctrl+S saves drafts without approving the page
    const onBatchSave = vi.fn().mockResolvedValue(undefined);
    render(
      <ReviewEditorPanel
        review={makeReview({ review_status: "in_review" })}
        selectedBlockId="blk-35-1"
        busyBlockId={null}
        onSelectBlock={vi.fn()}
        onSelectPrimaryRun={vi.fn()}
        onSaveEdit={vi.fn().mockResolvedValue(undefined)}
        onBatchSaveAndApprovePage={onBatchSave}
        onAcceptSuggestion={vi.fn().mockResolvedValue(undefined)}
        onRejectSuggestion={vi.fn().mockResolvedValue(undefined)}
        onChangePageStatus={vi.fn().mockResolvedValue(undefined)}
      />,
    );
    const area = screen.getByLabelText("Edit Telugu text for line 1");
    fireEvent.change(area, { target: { value: "తెలుగు పుస్తకం కొత్తగా" } });
    expect(screen.getByText(/1 unsaved/i)).toBeInTheDocument();
    fireEvent.keyDown(area, { key: "s", ctrlKey: true });
    await waitFor(() => {
      expect(onBatchSave).toHaveBeenCalledWith(
        expect.any(Array),
        expect.objectContaining({ markPageApproved: false, approveRemainingBlocks: false }),
      );
    });
  });
});
