"""Team alerts, instructor confirm reminders, Airtable write-back, manager reports, community link, Enrollware history.

Revision ID: 0025
Revises: 0024
Created: 2026-12-27

The SQL is migrations/sql/0025_alerts_reminders_history.sql (frozen), and the downgrade's is
migrations/sql/0025_alerts_reminders_history_down.sql.

  * team_alerts: what a desk must act on, raised once by the engine, marked handled from the Ops Hub.
  * Confirm reminders on assignments, and the 36-hour alert to vendor relations.
  * instructor_requests: what happened when an approved change was written to Airtable.
  * Enrollware's history (classes and registrations, past years included) and the name maps that match
    Enrollware's names to the booking engine's.
"""

from migrations.sqlfile import run_sql_file

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0025_alerts_reminders_history.sql")


def downgrade() -> None:
    run_sql_file("0025_alerts_reminders_history_down.sql")
