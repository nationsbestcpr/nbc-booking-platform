"""The waiting list with a saved card; students leave it themselves; no list at one-instructor locations.

Revision ID: 0023
Revises: 0022
Created: 2026-12-21

The SQL is migrations/sql/0023_waitlist_saved_card.sql (frozen), and the downgrade's is
migrations/sql/0023_waitlist_saved_card_down.sql. Build checklist, "Waitlist and seats" (12/17):

  * Joining saves the card (Stripe Checkout, setup mode). A seat freed 24+ hours before class is charged to it and
    given at once; never inside 24 hours (the list closes then). A refused card keeps the place until a new one is saved.
  * Students can leave the list themselves.
  * No waiting list where a co-instructor isn't possible: one-instructor locations get a limit of 0.
  * Everyone in a waiting group is named when joining (waitlist_entry_people), and the same-course rule
    (one email, one seat in a course per 18 months) is checked for each of them then.
"""

from migrations.sqlfile import run_sql_file

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0023_waitlist_saved_card.sql")


def downgrade() -> None:
    run_sql_file("0023_waitlist_saved_card_down.sql")
