"""Corporate codes: seats a company bought, used at checkout; the company contact's account and page.

Revision ID: 0027
Revises: 0026
Created: 2026-12-28

The SQL is migrations/sql/0027_corporate_codes.sql (frozen), and the downgrade's is
migrations/sql/0027_corporate_codes_down.sql. Build checklist e13 (12/16 decisions).
"""

from migrations.sqlfile import run_sql_file

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0027_corporate_codes.sql")


def downgrade() -> None:
    run_sql_file("0027_corporate_codes_down.sql")
