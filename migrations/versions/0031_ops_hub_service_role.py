"""Customer service works in the Ops Hub: its role becomes the Ops Hub's own service account.

Revision ID: 0031
Revises: 0030
Created: 2026-12-29

The SQL is migrations/sql/0031_ops_hub_service_role.sql (frozen), and the downgrade's is
migrations/sql/0031_ops_hub_service_role_down.sql. The people who held Customer service lose it
(their accounts are switched off as ops_hub_staff); the Ops Hub acts through its own account, NBC Ops Hub, and
names the person it acts for (12/29, Christopher).
"""

from migrations.sqlfile import run_sql_file

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0031_ops_hub_service_role.sql")


def downgrade() -> None:
    run_sql_file("0031_ops_hub_service_role_down.sql")
