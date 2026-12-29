"""A Superadmin approves refunds too; the helper instructor minimum is 13 (First Aid/CPR/AED) and 10 (BLS).

Revision ID: 0029
Revises: 0028
Created: 2026-12-29

The SQL is migrations/sql/0029_superadmin_refunds_helper_minimum.sql (frozen), and the downgrade's is
migrations/sql/0029_superadmin_refunds_helper_minimum_down.sql. Decided 12/29 (Christopher).
"""

from migrations.sqlfile import run_sql_file

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0029_superadmin_refunds_helper_minimum.sql")


def downgrade() -> None:
    run_sql_file("0029_superadmin_refunds_helper_minimum_down.sql")
