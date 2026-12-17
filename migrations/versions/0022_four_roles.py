"""Four roles, one per account: Superadmin, Customer service, Instructor, Student.

Revision ID: 0022
Revises: 0021
Created: 2026-12-17

The SQL is migrations/sql/0022_four_roles.sql (frozen), and the downgrade's is migrations/sql/0022_four_roles_down.sql.
Cleanup (12/17): only Superadmin, Customer service, Instructor and Student remain, and no account holds two.

  * roles.is_retired: Manager, Operations, Helper instructor recruiting, Second-class approver, Viewer and User are
    retired. They stay for the history (action log, revoked grants) but grant nothing and can't be given.
  * Customer service takes every office permission of the retired staff roles; Student takes User's.
  * Each account keeps its highest role (Superadmin, Customer service, Instructor, Student); the rest are revoked.
    Accounts that only held User become students, except instructor applicants, who keep no role.
  * trg_user_roles_one_role(): every later grant keeps it to one role. A new role replaces the old one; Student is
    never added to an instructor or staff account (they book with a separate student account).
  * Lead, helper and certified helper stay what they were: the job an instructor holds in one class.
"""

from migrations.sqlfile import run_sql_file

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0022_four_roles.sql")


def downgrade() -> None:
    run_sql_file("0022_four_roles_down.sql")
