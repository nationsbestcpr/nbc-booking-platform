"""Certified helpers on Instructor Training classes; no instructor chosen for two classes at the same time.

Revision ID: 0021
Revises: 0020
Created: 2026-12-17

The SQL is migrations/sql/0021_certified_helpers.sql (frozen), and the downgrade's is
migrations/sql/0021_certified_helpers_down.sql. Kim's desk (12/17): the engine must block instructor double booking,
and assignments must support helper instructors and certified helpers.

  * assignments.role and pay_records.role gain 'certified_helper'. The database decides who may be one: an
    Instructor Training class that hasn't started, a certification from the certified_helper_cert_types setting
    current on the class date, no time off, at most certified_helper_max on the class, and the teaching.helper_assign
    permission in the class's city. The pay is snapshotted from certified_helper_pay_cents.
  * One lead and one helper instructor per class stays the rule (the unique index now covers those two roles only).
  * bid_block_reason(): NBC can't choose an instructor who is already chosen for another class at the same time.
    Overlapping assigned classes were already refused by assignments_no_instructor_clash.
"""

from migrations.sqlfile import run_sql_file

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0021_certified_helpers.sql")


def downgrade() -> None:
    run_sql_file("0021_certified_helpers_down.sql")
