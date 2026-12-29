"""Temporary passwords for accounts the engine makes (a friend, a company contact, a phone booking).

Revision ID: 0036
Revises: 0035
Created: 2026-12-29

The SQL is migrations/sql/0036_temporary_passwords.sql (frozen), and the downgrade's is
migrations/sql/0036_temporary_passwords_down.sql. Christopher's testing notes, 12/29.
"""

from migrations.sqlfile import run_sql_file

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0036_temporary_passwords.sql")


def downgrade() -> None:
    run_sql_file("0036_temporary_passwords_down.sql")
