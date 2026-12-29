"""Staff alerts come from the Ops Hub: the engine records them and sends nothing to staff (switch, off).

Revision ID: 0032
Revises: 0031
Created: 2026-12-29

The SQL is migrations/sql/0032_staff_alerts_from_the_hub.sql (frozen), and the downgrade's is
migrations/sql/0032_staff_alerts_from_the_hub_down.sql. Build checklist item 6 (Bre, 12/28).
"""

from migrations.sqlfile import run_sql_file

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0032_staff_alerts_from_the_hub.sql")


def downgrade() -> None:
    run_sql_file("0032_staff_alerts_from_the_hub_down.sql")
