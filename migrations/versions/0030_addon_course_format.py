"""An add-on's course can be limited to blended or classroom classes (Enrollware course types).

Revision ID: 0030
Revises: 0029
Created: 2026-12-29

The SQL is migrations/sql/0030_addon_course_format.sql (frozen), and the downgrade's is
migrations/sql/0030_addon_course_format_down.sql. Healthcare CEU access (hcpm) becomes classroom-only for
First Aid/CPR/AED, as on Enrollware's course types (12/29, Christopher).
"""

from migrations.sqlfile import run_sql_file

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0030_addon_course_format.sql")


def downgrade() -> None:
    run_sql_file("0030_addon_course_format_down.sql")
