"""Pydantic request and response models for the v1 REST API."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field, model_validator


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class ErrorResponse(BaseModel):
    error: ErrorBody


class HealthResponse(BaseModel):
    status: str
    database: str
    workspace: str = "ready"


class EngineCapabilityResponse(BaseModel):
    available: bool
    reason: str | None = None
    model_id: str


class CapabilitiesResponse(BaseModel):
    platform_machine: str
    auth_enabled: bool
    guest_ocr_enabled: bool = True
    admin_delete_requires_auth: bool = False
    book_delete_enabled: bool = False
    max_upload_mb: int
    max_pdf_pages: int
    engines: dict[str, EngineCapabilityResponse]


class BookUploadResponse(BaseModel):
    book_id: UUID
    title: str
    page_count: int
    source_sha256: str
    status: str
    duplicate: bool = False


class BookSummaryResponse(BaseModel):
    book_id: UUID
    title: str
    author: str | None
    publisher: str | None
    publication_year: int | None
    subject: str | None = None
    description: str | None = None
    language_code: str
    orthography_profile: str
    original_filename: str
    source_sha256: str
    page_count: int
    rights_status: str
    training_consent: bool
    processing_state: str = "uploaded"
    calibration_start_page: int | None = None
    calibration_page_count: int | None = None
    calibration_end_page: int | None = None
    calibration_completed_at: datetime | None = None
    approved_pages_count: int = 0
    flagged_pages_count: int = 0
    ocr_covered_pages_count: int = 0
    created_at: datetime
    updated_at: datetime
    scanned_pages_count: int
    digital_text_pages_count: int
    mixed_pages_count: int


class LearnedCharPatternItem(BaseModel):
    from_seq: str
    to_seq: str
    occurrences: int
    examples: list[str] = Field(default_factory=list)


class BookCalibrationStatusResponse(BaseModel):
    book_id: UUID
    page_count: int
    processing_state: str
    calibration_start_page: int | None = None
    calibration_page_count: int | None = None
    calibration_range_end: int | None = None
    book_end_page: int
    skipped_front_pages_count: int = 0
    remaining_start_page: int | None = None
    remaining_end_page: int | None = None
    remaining_pages_count: int = 0
    calibration_pages_ocred: int = 0
    calibration_pages_approved: int = 0
    calibration_completed_at: datetime | None = None
    learned_word_rules_count: int = 0
    learned_char_patterns: list[LearnedCharPatternItem] = Field(default_factory=list)
    conflicting_rules_count: int = 0
    auto_applied_blocks_count: int = 0
    newly_harvested_rules_count: int = 0
    approved_reference_pages_count: int = 0
    book_vocab_size: int = 0


class CalibrationStartRequest(BaseModel):
    start_page: int = Field(default=1, ge=1)
    calibration_page_count: int = Field(default=5, ge=1)
    end_page: int | None = Field(default=None, ge=1)
    engines: list[str] = Field(default_factory=lambda: ["paddle_ppocrv5_te", "tesseract_tel_best"], min_length=1)
    render_dpi: int = Field(default=300, ge=72, le=600)
    preprocessing_profile: str = Field(default="none")
    tesseract_psm: int = Field(default=6, ge=0, le=13)
    include_digital_text_pages: bool = False
    force_rerun: bool = False


class CalibrationProcessRemainingRequest(BaseModel):
    start_page: int | None = Field(default=None, ge=1)
    engines: list[str] = Field(default_factory=lambda: ["paddle_ppocrv5_te", "tesseract_tel_best"], min_length=1)
    render_dpi: int = Field(default=300, ge=72, le=600)
    preprocessing_profile: str = Field(default="none")
    tesseract_psm: int = Field(default=6, ge=0, le=13)
    include_digital_text_pages: bool = False
    force_rerun: bool = False
    apply_calibration_corrections: bool = True


class BookStateUpdateRequest(BaseModel):
    processing_state: str = Field(..., max_length=32)


class CalibrationReapplyResponse(BaseModel):
    book_id: UUID
    pages_scanned: int
    pages_updated: int
    blocks_updated: int
    active_rules_count: int


class LegacyCorrectionNormalizeResponse(BaseModel):
    inspected_count: int
    split_legacy_rows: int
    cleaned_punct_rows: int
    created_word_rules: int
    merged_duplicates: int


class BookTrainingConsentRequest(BaseModel):
    training_consent: bool
    harvest_existing: bool = True


class BookTrainingConsentResponse(BaseModel):
    book_id: UUID
    training_consent: bool
    harvested_crops_count: int
    total_book_samples: int


class TrainingBookSummaryItem(BaseModel):
    book_id: UUID
    title: str
    training_consent: bool
    verified_samples_count: int


class TrainingDatasetSummaryResponse(BaseModel):
    total_verified_samples: int
    unique_crop_hashes: int
    consented_books_count: int
    selected_book_consent: bool | None = None
    selected_book_samples: int = 0
    books: list[TrainingBookSummaryItem] = Field(default_factory=list)


class TrainingDatasetExportRequest(BaseModel):
    book_id: UUID | None = None
    val_ratio: float = Field(default=0.15, ge=0.05, le=0.4)


class TrainingDatasetExportResponse(BaseModel):
    export_id: UUID
    filename: str
    total_samples: int
    train_count: int
    val_count: int
    deduplicated_skipped: int
    archive_sha256: str
    download_url: str
    created_at: datetime


class BookListResponse(BaseModel):
    items: list[BookSummaryResponse]


class PageSummaryResponse(BaseModel):
    page_id: UUID
    page_number: int
    page_kind: str
    width_px: int | None
    height_px: int | None
    render_dpi: int | None
    extracted_text_char_count: int
    image_coverage_ratio: float
    review_status: str
    has_image: bool


class BookPagesResponse(BaseModel):
    book_id: UUID
    page_count: int
    items: list[PageSummaryResponse]


class DigitalTextPageResponse(BaseModel):
    book_id: UUID
    page_number: int
    page_kind: str
    source: str = "pdf_digital_text_extraction"
    extracted_text_char_count: int
    text: str
    review_status: str | None = None


class PageRangeSpec(BaseModel):
    start: int = Field(ge=1)
    end: int = Field(ge=1)


class OCRRunCreateRequest(BaseModel):
    engines: list[str] = Field(default_factory=lambda: ["paddle_ppocrv5_te", "tesseract_tel_best"], min_length=1)
    page_range: PageRangeSpec | None = None
    render_dpi: int = Field(default=300, ge=72, le=600)
    preprocessing_profile: str = Field(default="none")
    tesseract_psm: int = Field(default=6, ge=0, le=13)
    include_digital_text_pages: bool = False
    force_rerun: bool = False
    apply_calibration_corrections: bool | None = None


class OCRRunCreateResponse(BaseModel):
    ocr_run_id: UUID
    ocr_run_ids: list[UUID]
    job_id: UUID
    status: str
    pages_total: int
    reused_existing: bool = False


class CalibrationRunResponse(OCRRunCreateResponse):
    calibration: BookCalibrationStatusResponse


class OCRRunStatusResponse(BaseModel):
    ocr_run_id: UUID
    book_id: UUID
    job_id: UUID | None
    engine: str | None
    model_id: str | None
    status: str
    progress_current: int
    progress_total: int
    config: dict[str, Any]
    started_at: datetime | None
    completed_at: datetime | None
    error_summary: str | None
    error_details: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class OCRBlockResponse(BaseModel):
    block_id: UUID
    block_index: int
    reading_order: int | None
    block_type: str
    text: str
    normalized_text: str | None
    confidence: float | None
    polygon: list[list[float]] | None


class PageOCRResponse(BaseModel):
    ocr_run_id: UUID
    page_number: int
    page_kind: str
    engine: str | None
    model_id: str | None
    status: str
    blocks: list[OCRBlockResponse]


class BookOCRRunSummary(BaseModel):
    ocr_run_id: UUID
    engine: str | None
    model_id: str | None
    status: str
    progress_current: int = 0
    progress_total: int = 0
    started_at: datetime | None = None
    error_summary: str | None = None
    config: dict[str, Any]
    created_at: datetime
    completed_at: datetime | None


class BookOCRRunsResponse(BaseModel):
    book_id: UUID
    items: list[BookOCRRunSummary]


class ReviewEditHistoryItem(BaseModel):
    edit_id: UUID
    previous_text: str
    edited_text: str
    action: str
    reviewer_id: str | None
    review_note: str | None
    applied_rules: list[dict[str, Any]] | None = None
    created_at: datetime


class AutoAppliedRuleItem(BaseModel):
    correction_id: str | None = None
    original: str
    replacement: str
    scope: str = "book_only"
    unit_type: str = "word"
    context_match: str = "medium"
    confidence: float = 0.9
    reason: str = ""


class CorrectionSuggestionItem(BaseModel):
    correction_id: UUID
    incorrect_text: str
    corrected_text: str
    left_context: str | None
    right_context: str | None
    correction_type: str | None
    unit_type: str = "word"
    scope: str
    status: str
    approved_count: int
    rejected_count: int
    reliability_score: float = 0.75
    context_match: str
    source_book_count: int
    has_conflict: bool = False
    proposed_block_text: str | None = None


class ReviewBlockResponse(BaseModel):
    block_id: UUID
    block_index: int
    reading_order: int | None
    block_type: str
    block_role: str = "paragraph"
    raw_text: str
    normalized_text: str | None
    current_text: str
    is_edited: bool
    latest_action: str | None
    auto_applied_flag: bool = False
    auto_applied_rules: list[AutoAppliedRuleItem] = Field(default_factory=list)
    confidence: float | None
    low_confidence_flag: bool
    disagreement_flag: bool
    short_or_empty_flag: bool
    comparator_text: str | None
    polygon: list[list[float]] | None
    bbox: list[float] | None
    suggestions: list[CorrectionSuggestionItem] = Field(default_factory=list)
    edit_history: list[ReviewEditHistoryItem]


class PageReprocessCandidateSummary(BaseModel):
    candidate_run_id: UUID
    engine: str | None = None
    model_id: str | None = None
    run_status: str
    candidate_status: str
    previous_primary_run_id: UUID | None = None
    created_at: datetime
    completed_at: datetime | None = None
    error_summary: str | None = None


class PageReviewResponse(BaseModel):
    book_id: UUID
    book_title: str
    page_id: UUID
    page_number: int
    page_count: int
    page_kind: str
    width_px: int | None
    height_px: int | None
    render_dpi: int | None
    review_status: str
    digital_text_content: str | None
    available_runs: list[BookOCRRunSummary]
    primary_run_id: UUID | None
    primary_engine: str | None
    primary_model_id: str | None
    comparator_run_id: UUID | None
    comparator_engine: str | None
    blocks: list[ReviewBlockResponse]
    page_reprocess_candidates: list[PageReprocessCandidateSummary] = Field(default_factory=list)


class BlockEditRequest(BaseModel):
    edited_text: str = Field(..., max_length=20_000)
    action: str = Field(default="corrected", max_length=32)
    block_role: str | None = Field(default=None, max_length=32)
    review_note: str | None = Field(default=None, max_length=1_000)
    reviewer_id: str | None = Field(default=None, max_length=100)
    add_to_correction_memory: bool = False
    memory_scope: str = Field(default="book_only", max_length=32)
    correction_type: str | None = Field(default=None, max_length=32)
    incorrect_span: str | None = Field(default=None, max_length=500)
    corrected_span: str | None = Field(default=None, max_length=500)
    auto_filter_noise: bool = False
    reject_auto_applied_rules: bool = False


class PageAutocorrectRequest(BaseModel):
    primary_run_id: UUID | None = None
    use_correction_memory: bool = True
    use_dictionary: bool = True
    use_sentence_context: bool = True
    min_confidence: float = Field(default=0.78, ge=0.5, le=0.99)
    current_texts: dict[str, str] = Field(default_factory=dict, max_length=500)


class AutocorrectChangeItem(BaseModel):
    original: str
    replacement: str
    source: str
    confidence: float
    reason: str


class BlockAutocorrectProposal(BaseModel):
    block_id: UUID
    original_text: str
    proposed_text: str
    changes: list[AutocorrectChangeItem] = Field(default_factory=list)


class PageAutocorrectResponse(BaseModel):
    book_id: UUID
    page_number: int
    primary_run_id: UUID | None
    lexicon_word_count: int
    total_blocks_scanned: int
    changed_blocks_count: int
    total_changes_count: int
    blocks: list[BlockAutocorrectProposal] = Field(default_factory=list)


class BatchBlockEditItem(BaseModel):
    block_id: UUID
    edited_text: str = Field(..., max_length=20_000)
    action: str = Field(default="corrected", max_length=32)
    block_role: str | None = Field(default=None, max_length=32)
    review_note: str | None = Field(default=None, max_length=1_000)
    reviewer_id: str | None = Field(default=None, max_length=100)
    add_to_correction_memory: bool = True
    memory_scope: str = Field(default="book_only", max_length=32)
    correction_type: str | None = Field(default=None, max_length=32)


class PageBatchSaveRequest(BaseModel):
    primary_run_id: UUID | None = None
    edits: list[BatchBlockEditItem] = Field(default_factory=list, max_length=500)
    approve_remaining_blocks: bool = True
    mark_page_approved: bool = True


class PageBatchSaveResponse(BaseModel):
    book_id: UUID
    page_number: int
    saved_edits_count: int
    approved_blocks_count: int
    correction_memory_created_count: int
    correction_memory_skipped_noise_count: int
    page_review_status: str


class BlockEditResponse(BaseModel):
    edit_id: UUID
    block_id: UUID
    raw_text: str
    previous_text: str
    current_text: str
    action: str
    block_role: str = "paragraph"
    page_review_status: str
    correction_memory_id: UUID | None = None
    created_at: datetime


class ManualBlockCreateRequest(BaseModel):
    text: str = Field(max_length=50_000)
    block_role: str = "paragraph"
    primary_run_id: UUID | None = None
    bbox: list[float] | None = Field(default=None, min_length=4, max_length=4)


class ManualBlockCreateResponse(BaseModel):
    block_id: UUID
    ocr_run_id: UUID
    block_index: int
    reading_order: int | None
    block_type: str
    block_role: str
    raw_text: str
    current_text: str


class DigitalTextUpdateRequest(BaseModel):
    text: str = Field(max_length=200_000)

    @model_validator(mode="before")
    @classmethod
    def _coerce_legacy_field(cls, data: Any) -> Any:
        if isinstance(data, dict) and "text" not in data and "digital_text_content" in data:
            return {**data, "text": data["digital_text_content"]}
        return data


class PageReviewStatusRequest(BaseModel):
    review_status: str
    primary_run_id: UUID | None = None


class PageReviewStatusResponse(BaseModel):
    book_id: UUID
    page_number: int
    review_status: str


class CorrectionMemoryRecord(BaseModel):
    correction_id: UUID
    language_code: str
    incorrect_text: str
    normalized_incorrect: str | None = None
    corrected_text: str
    left_context: str | None
    right_context: str | None
    correction_type: str | None
    unit_type: str = "word"
    scope: str
    book_id: UUID | None
    source_book_title: str | None = None
    source_ocr_block_id: UUID | None
    source_page_number: int | None = None
    status: str
    approved_count: int
    rejected_count: int
    reliability_score: float = 0.75
    has_conflict: bool = False
    conflict_count: int = 0
    last_used_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class CorrectionSearchResponse(BaseModel):
    items: list[CorrectionSuggestionItem]


class CorrectionListResponse(BaseModel):
    items: list[CorrectionMemoryRecord]
    total_count: int = 0
    global_count: int = 0
    book_specific_count: int = 0
    conflicts_count: int = 0


class CorrectionRejectRequest(BaseModel):
    disable: bool = False


class CorrectionStatusRequest(BaseModel):
    status: str
    scope: str | None = None


class CorrectionUpdateRequest(BaseModel):
    corrected_text: str | None = Field(default=None, max_length=500)
    left_context: str | None = Field(default=None, max_length=500)
    right_context: str | None = Field(default=None, max_length=500)
    correction_type: str | None = Field(default=None, max_length=50)
    unit_type: str | None = Field(default=None, max_length=20)
    scope: str | None = Field(default=None, max_length=20)
    status: str | None = Field(default=None, max_length=20)
    clear_context: bool = False


class ExportCreateRequest(BaseModel):
    format: str = "docx"
    layout_mode: str = "page_preserving"
    text_version: str = "human_approved"
    primary_run_id: UUID | None = None
    font_family: str = "Noto Serif Telugu"
    body_font_size: int = Field(default=12, ge=8, le=28)
    include_page_numbers: bool = True
    include_table_of_contents: bool = False


class ExportRecordResponse(BaseModel):
    export_id: UUID
    book_id: UUID
    transcript_version_id: UUID | None
    format: str
    layout_mode: str
    text_version: str
    font_family: str
    filename: str
    status: str
    is_fully_reviewed: bool
    validation: dict[str, Any]
    download_url: str
    manifest_url: str
    created_at: datetime


class ExportListResponse(BaseModel):
    book_id: UUID
    items: list[ExportRecordResponse]


class DictionaryStatsResponse(BaseModel):
    available: bool
    has_definitions_db: bool
    total_words: int
    words_with_definitions: int
    total_definitions: int
    custom_words_count: int
    source_definition_counts: dict[str, int] = Field(default_factory=dict)
    built_at: str | None = None


class DictionaryDefinitionItem(BaseModel):
    source: str
    lang: str
    definition: str


class DictionarySuggestionItem(BaseModel):
    word: str
    confidence: float
    reason: str


class DictionarySearchItem(BaseModel):
    word: str
    weight: int
    sources: list[str] = Field(default_factory=list)
    translit: str = ""
    has_definition: bool = False
    is_custom: bool = False
    custom_word_id: UUID | None = None
    definitions: list[DictionaryDefinitionItem] = Field(default_factory=list)


class DictionarySearchResponse(BaseModel):
    query: str
    detected_mode: str
    exact_match: bool
    items: list[DictionarySearchItem] = Field(default_factory=list)
    did_you_mean: list[DictionarySuggestionItem] = Field(default_factory=list)


class DictionaryWordDetailResponse(BaseModel):
    word: str
    found: bool
    is_valid_word: bool
    weight: int
    sources: list[str] = Field(default_factory=list)
    translit: str = ""
    is_custom: bool = False
    custom_word_id: UUID | None = None
    definitions: list[DictionaryDefinitionItem] = Field(default_factory=list)
    did_you_mean: list[DictionarySuggestionItem] = Field(default_factory=list)


class DictionaryTextCheckRequest(BaseModel):
    text: str = Field(min_length=1, max_length=20000)


class DictionaryTextIssueItem(BaseModel):
    token: str
    token_index: int
    best_replacement: str | None = None
    confidence: float | None = None
    reason: str
    suggestions: list[str] = Field(default_factory=list)


class DictionaryTextCheckResponse(BaseModel):
    total_telugu_words: int
    known_words_count: int
    unknown_words_count: int
    issues: list[DictionaryTextIssueItem] = Field(default_factory=list)


class CustomDictionaryWordCreateRequest(BaseModel):
    word: str = Field(min_length=1, max_length=120)
    translit: str | None = None
    meaning_en: str | None = None
    meaning_te: str | None = None
    notes: str | None = None


class CustomDictionaryWordRecord(BaseModel):
    word_id: UUID
    language_code: str
    word: str
    translit: str | None = None
    meaning_en: str | None = None
    meaning_te: str | None = None
    notes: str | None = None
    created_at: datetime
    updated_at: datetime


class CustomDictionaryWordListResponse(BaseModel):
    items: list[CustomDictionaryWordRecord] = Field(default_factory=list)


class ReferenceSnippetItem(BaseModel):
    block_index: int
    raw_text: str
    corrected_text: str
    source: str


class ReferencePageSummaryItem(BaseModel):
    page_id: UUID
    page_number: int
    page_kind: str
    review_status: str
    is_approved: bool
    edited_blocks_count: int
    approved_blocks_count: int
    learned_rules_count: int
    training_crops_count: int
    has_training_samples: bool
    correction_types: list[str] = Field(default_factory=list)
    matched_snippets: list[ReferenceSnippetItem] = Field(default_factory=list)
    last_edited_at: datetime | None = None


class ReferenceLibraryResponse(BaseModel):
    book_id: UUID
    book_title: str
    total_count: int
    approved_pages_count: int
    corrected_pages_count: int
    pages_with_rules_count: int
    pages_with_training_samples_count: int
    items: list[ReferencePageSummaryItem] = Field(default_factory=list)


class ReferenceBlockItem(BaseModel):
    block_id: UUID
    block_index: int
    block_role: str = "paragraph"
    raw_text: str
    current_text: str
    is_edited: bool
    latest_action: str | None = None
    confidence: float | None = None
    auto_applied_flag: bool = False
    auto_applied_rules: list[AutoAppliedRuleItem] = Field(default_factory=list)
    has_training_sample: bool = False
    edit_history: list[ReviewEditHistoryItem] = Field(default_factory=list)


class ReferencePageDetailResponse(BaseModel):
    book_id: UUID
    book_title: str
    page_id: UUID
    page_number: int
    page_count: int
    page_kind: str
    width_px: int | None = None
    height_px: int | None = None
    review_status: str
    primary_run_id: UUID | None = None
    primary_engine: str | None = None
    primary_model_id: str | None = None
    digital_text_content: str | None = None
    edited_blocks_count: int = 0
    training_crops_count: int = 0
    has_training_samples: bool = False
    blocks: list[ReferenceBlockItem] = Field(default_factory=list)
    learned_rules: list[CorrectionMemoryRecord] = Field(default_factory=list)


class PromoteReferenceCorrectionRequest(BaseModel):
    incorrect_text: str = Field(..., min_length=1, max_length=500)
    corrected_text: str = Field(..., min_length=1, max_length=500)
    left_context: str | None = Field(default=None, max_length=500)
    right_context: str | None = Field(default=None, max_length=500)
    scope: str = Field(default="book_only", max_length=32)
    correction_type: str | None = Field(default=None, max_length=32)
    source_page_number: int | None = Field(default=None, ge=1)
    source_ocr_block_id: UUID | None = None


class PageReprocessRequest(BaseModel):
    engine: str | None = None
    render_dpi: int = Field(default=300, ge=72, le=600)
    preprocessing_profile: str = Field(default="none")
    tesseract_psm: int = Field(default=6, ge=0, le=13)
    apply_book_rules: bool = True
    use_book_vocab_context: bool = True
    apply_char_patterns: bool = True


class PageReprocessLearningContext(BaseModel):
    approved_reference_pages_count: int = 0
    active_book_rules_count: int = 0
    book_vocab_size: int = 0
    recurring_char_patterns_count: int = 0
    apply_book_rules: bool = True
    use_book_vocab_context: bool = True
    apply_char_patterns: bool = True


class PageReprocessStartResponse(BaseModel):
    candidate_run_id: UUID
    job_id: UUID
    book_id: UUID
    page_number: int
    engine: str | None = None
    model_id: str | None = None
    status: str
    candidate_status: str
    previous_primary_run_id: UUID | None = None
    learning_context: PageReprocessLearningContext


class PageReprocessLineDiffItem(BaseModel):
    line_number: int
    previous_raw_text: str | None = None
    previous_current_text: str | None = None
    candidate_raw_text: str | None = None
    candidate_text: str | None = None
    changed: bool = False
    applied_rules: list[AutoAppliedRuleItem] = Field(default_factory=list)


class PageReprocessCompareResponse(BaseModel):
    book_id: UUID
    page_number: int
    page_review_status: str
    is_page_approved: bool
    has_manual_edits: bool
    candidate_run_id: UUID
    candidate_status: str
    run_status: str
    error_summary: str | None = None
    candidate_engine: str | None = None
    candidate_model_id: str | None = None
    previous_primary_run_id: UUID | None = None
    previous_engine: str | None = None
    previous_raw_text: str = ""
    previous_current_text: str = ""
    candidate_raw_text: str = ""
    candidate_learned_text: str = ""
    applied_rules_count: int = 0
    applied_rules: list[AutoAppliedRuleItem] = Field(default_factory=list)
    previous_line_count: int = 0
    candidate_line_count: int = 0
    changed_lines_count: int = 0
    text_changed_vs_current: bool = False
    text_changed_vs_previous_raw: bool = False
    line_diffs: list[PageReprocessLineDiffItem] = Field(default_factory=list)
    config: dict[str, Any] = Field(default_factory=dict)


class PageReprocessDecisionRequest(BaseModel):
    decision: str = Field(..., max_length=32)
    keep_page_approved: bool = False


class PageReprocessDecisionResponse(BaseModel):
    book_id: UUID
    page_number: int
    candidate_run_id: UUID
    decision: str
    candidate_status: str
    active_run_id: UUID | None = None
    page_review_status: str
