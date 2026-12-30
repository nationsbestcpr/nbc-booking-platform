"""12/31: NBC's shared Zoom room for online classes (as Enrollware's online confirmation sends it).

Revision ID: 0042
Revises: 0041
Created: 2026-12-31
"""

from migrations.sqlfile import run_sql_file

revision = "0042"
down_revision = "0041"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0042_online_class_zoom_room.sql")


def downgrade() -> None:
    run_sql_file("0042_online_class_zoom_room_down.sql")
