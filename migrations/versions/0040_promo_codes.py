"""Promo codes (12/29 meeting): SC-, BC- and DC- prefixes; discount codes, percent or dollars off, with an end date.

Revision ID: 0040
Revises: 0039
Created: 2026-12-30
"""

from migrations.sqlfile import run_sql_file

revision = "0040"
down_revision = "0039"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0040_promo_codes.sql")


def downgrade() -> None:
    run_sql_file("0040_promo_codes_down.sql")
