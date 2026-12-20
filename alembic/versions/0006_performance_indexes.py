"""Add composite PostgreSQL indexes for review, calibration, training, and export hot queries.

Revision ID: 0006_performance_indexes
Revises: 0005_calibration_word_memory
Create Date: 2026-12-20
"""

from __future__ import annotations

from alembic import op

revision = "0006_performance_indexes"
down_revision = "0005_calibration_word_memory"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_book_pages_book_review_status",
        "book_pages",
        ["book_id", "review_status"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_review_edits_action_block",
        "review_edits",
        ["action", "ocr_block_id"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_correction_memory_book_scope_status",
        "correction_memory",
        ["book_id", "scope", "status"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_training_samples_book_allowed",
        "training_samples",
        ["book_id", "allowed_for_training"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_training_samples_book_crop_key",
        "training_samples",
        ["book_id", "image_crop_storage_key"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_exports_book_created",
        "exports",
        ["book_id", "created_at"],
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index("ix_exports_book_created", table_name="exports", if_exists=True)
    op.drop_index("ix_training_samples_book_crop_key", table_name="training_samples", if_exists=True)
    op.drop_index("ix_training_samples_book_allowed", table_name="training_samples", if_exists=True)
    op.drop_index("ix_correction_memory_book_scope_status", table_name="correction_memory", if_exists=True)
    op.drop_index("ix_review_edits_action_block", table_name="review_edits", if_exists=True)
    op.drop_index("ix_book_pages_book_review_status", table_name="book_pages", if_exists=True)
