"""Online booking closes before class day (a Business setting); phone bookings run until the class starts.

Revision ID: 0037
Revises: 0036
Created: 2026-12-29

The SQL is migrations/sql/0037_online_booking_close.sql (frozen), and the downgrade's is
migrations/sql/0037_online_booking_close_down.sql. Christopher's testing notes, 12/29.
"""

from migrations.sqlfile import run_sql_file

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0037_online_booking_close.sql")


def downgrade() -> None:
    run_sql_file("0037_online_booking_close_down.sql")
