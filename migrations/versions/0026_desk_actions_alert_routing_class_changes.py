"""Desk actions, alert routing and staff groups, class changes, helper-instructor cutoff, birth dates.

Revision ID: 0026
Revises: 0025
Created: 2026-12-28

The SQL is migrations/sql/0026_desk_actions_alert_routing_class_changes.sql (frozen), and the downgrade's is
migrations/sql/0026_desk_actions_alert_routing_class_changes_down.sql. Build checklist, booking engine section:

  * Staff groups (Class processing, Refund approvers and the desks) and who gets each team alert, urgent ones on
    Microsoft Teams and the rest emailed through GHL.
  * The Ops Hub's unassign time, cancelled-class notices, class changes with an Accept link, the helper-instructor
    cutoff, and settings for the desk's review and survey links.
"""

from migrations.sqlfile import run_sql_file

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0026_desk_actions_alert_routing_class_changes.sql")


def downgrade() -> None:
    run_sql_file("0026_desk_actions_alert_routing_class_changes_down.sql")
