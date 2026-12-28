"""Only active 1099 instructors (Airtable STATUS Active + Employment Type 1099) can sign in to the portal.

Revision ID: 0028
Revises: 0027
Created: 2026-12-29

The SQL is migrations/sql/0028_instructor_portal_active_1099.sql (frozen), and the downgrade's is
migrations/sql/0028_instructor_portal_active_1099_down.sql. Decided 12/29 (Christopher): applies to the test and live sites.
"""

from migrations.sqlfile import run_sql_file

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0028_instructor_portal_active_1099.sql")


def downgrade() -> None:
    run_sql_file("0028_instructor_portal_active_1099_down.sql")
