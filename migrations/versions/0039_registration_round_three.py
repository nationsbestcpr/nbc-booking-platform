"""Registration changes from the 12/29 meeting: 5-hour online cutoff, Bring a Friend $75 for up to 2 friends,
required birth date, credits paused, individual or business bookings.

Revision ID: 0039
Revises: 0038
Created: 2026-12-30
"""

from migrations.sqlfile import run_sql_file

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0039_registration_round_three.sql")


def downgrade() -> None:
    run_sql_file("0039_registration_round_three_down.sql")
