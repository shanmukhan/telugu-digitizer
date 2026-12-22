"""Add optional subject/category and description metadata columns to books.

Revision ID: 0007_book_metadata_fields
Revises: 0006_performance_indexes
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007_book_metadata_fields"
down_revision = "0006_performance_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("books", sa.Column("subject", sa.String(120), nullable=True))
    op.add_column("books", sa.Column("description", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("books", "description")
    op.drop_column("books", "subject")
