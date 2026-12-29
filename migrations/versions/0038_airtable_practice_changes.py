"""Pretend Airtable edits for the test site (cancel a class, move it to a new date, time or place).

Revision ID: 0038
Revises: 0037
Created: 2026-12-29

The SQL is migrations/sql/0038_airtable_practice_changes.sql (frozen), and the downgrade's is
migrations/sql/0038_airtable_practice_changes_down.sql. Christopher's request, 12/29: test Airtable cancellations
and changes without touching the real base.
"""

from migrations.sqlfile import run_sql_file

revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0038_airtable_practice_changes.sql")


def downgrade() -> None:
    run_sql_file("0038_airtable_practice_changes_down.sql")
