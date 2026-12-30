"""12/30 2:30 PM meeting: birth month and year on the account, business seat caps, text consent wording, the
instructor renewal code, and self-unassigning ("I can't teach it").

Revision ID: 0043
Revises: 0042
Created: 2026-12-31
"""

from migrations.sqlfile import run_sql_file

revision = "0043"
down_revision = "0042"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0043_meeting_1230.sql")


def downgrade() -> None:
    run_sql_file("0043_meeting_1230_down.sql")
