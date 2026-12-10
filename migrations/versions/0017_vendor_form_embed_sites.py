"""Which websites may embed the vendor application.

Revision ID: 0017
Revises: 0016
Created: 2026-12-10

The SQL is migrations/sql/0017_vendor_form_embed_sites.sql (frozen). Adds the setting vendor_form_embed_sites
(default "*": any website), edited on Recruiting → Recruiting settings. Data only: no table changes.
"""

from migrations.sqlfile import run_sql, run_sql_file

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0017_vendor_form_embed_sites.sql")


def downgrade() -> None:
    run_sql("DELETE FROM app_settings WHERE key = 'vendor_form_embed_sites';")
