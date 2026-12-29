"""Virtual classes: a class type with no address or room for the student, kits that ship, joining details.

Revision ID: 0033
Revises: 0032
Created: 2026-12-29

The SQL is migrations/sql/0033_virtual_classes.sql (frozen), and the downgrade's is
migrations/sql/0033_virtual_classes_down.sql. Build checklist item 7 (Bre, 12/29 email).
"""

from migrations.sqlfile import run_sql_file

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0033_virtual_classes.sql")


def downgrade() -> None:
    run_sql_file("0033_virtual_classes_down.sql")
