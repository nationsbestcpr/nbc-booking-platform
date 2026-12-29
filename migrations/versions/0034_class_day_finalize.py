"""The class-day checklist and "Finalize the Class": roster verified, class over, grades, notes, review, finalize.

Revision ID: 0034
Revises: 0033
Created: 2026-12-29

The SQL is migrations/sql/0034_class_day_finalize.sql (frozen), and the downgrade's is
migrations/sql/0034_class_day_finalize_down.sql. Build checklist item 8 (Bre, Kim, Ella).
"""

from migrations.sqlfile import run_sql_file

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0034_class_day_finalize.sql")


def downgrade() -> None:
    run_sql_file("0034_class_day_finalize_down.sql")
