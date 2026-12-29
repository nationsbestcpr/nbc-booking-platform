"""NBC's refund and transfer policies (word for word from the Ops Hub) and the desk's rules.

Revision ID: 0035
Revises: 0034
Created: 2026-12-29

The SQL is migrations/sql/0035_policies.sql (frozen), and the downgrade's is
migrations/sql/0035_policies_down.sql. Build checklist item 20 (e28).
"""

from migrations.sqlfile import run_sql_file

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0035_policies.sql")


def downgrade() -> None:
    run_sql_file("0035_policies_down.sql")
