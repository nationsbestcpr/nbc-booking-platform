"""12/29 test review: mailing address on every booking, business seats to 24 and price tiers, follow-up questions, Stripe promo codes.

Revision ID: 0041
Revises: 0040
Created: 2026-12-30
"""

from migrations.sqlfile import run_sql_file

revision = "0041"
down_revision = "0040"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0041_registration_steps.sql")


def downgrade() -> None:
    run_sql_file("0041_registration_steps_down.sql")
