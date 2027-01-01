"""12/30 meeting (mt1230-37/38): a per-student note on the roster, picked from a list in Business settings. A
student with a note is held from certificate processing until the office resolves it.

Revision ID: 0044
Revises: 0043
Created: 2027-01-02
"""

from migrations.sqlfile import run_sql_file

revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0044_roster_notes.sql")


def downgrade() -> None:
    run_sql_file("0044_roster_notes_down.sql")
