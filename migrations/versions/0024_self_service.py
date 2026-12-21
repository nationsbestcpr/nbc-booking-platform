"""Students move or turn in their own bookings, certificate links, and the 24-hour transfer rule.

Revision ID: 0024
Revises: 0023
Created: 2026-12-22

The SQL is migrations/sql/0024_self_service.sql (frozen), and the downgrade's is
migrations/sql/0024_self_service_down.sql. From the 12/16 decisions:

  * Self-service transfers: a student moves their own seat to a class of the same course nearby over the next two
    weeks. No transfer inside 24 hours of either class (self-service, or a customer's request to customer service).
  * Credit codes: a booked seat turned into a code worth what it paid, usable by anyone at checkout.
  * Certificate links recorded by the Ops Hub; the student's page shows a delay notice when one is late.
"""

from migrations.sqlfile import run_sql_file

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0024_self_service.sql")


def downgrade() -> None:
    run_sql_file("0024_self_service_down.sql")
