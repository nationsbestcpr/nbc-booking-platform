"""Instructor bids.

Revision ID: 0013
Revises: 0012
Created: 2026-12-01

The SQL is migrations/sql/0013_instructor_bids.sql (frozen). Adds:
  * class_offers: 'chosen' (a lead waits for Airtable's ASSIGN INSTRUCTOR), chosen_request_id / chosen_by_user_id /
    chosen_at, closed_reason; one live offer (open or chosen) per class and role;
  * class_offer_requests: 'chosen' and 'closed', awarded_notice_at, updated_at;
  * class_offer_notices (open classes already listed in an instructor's notice);
  * bid_block_reason() and the rules: who may request (current certification, city, HUB first-dibs window, no clash,
    no time off), who may choose (teaching.award / teaching.helper_assign in the class's city), and an assignment
    settling its class's offer;
  * settings bids_hub_first_days, bids_days_ahead, bids_notice_hour, bids_notice_last_on.
"""

from migrations.sqlfile import run_sql, run_sql_file

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0013_instructor_bids.sql")


def downgrade() -> None:
    run_sql("""
        DELETE FROM app_settings WHERE key IN ('bids_hub_first_days', 'bids_days_ahead', 'bids_notice_hour',
                                               'bids_notice_last_on');
        DROP TRIGGER assignments_settle_offer ON assignments;
        DROP FUNCTION trg_assignment_settles_offer();
        DROP TRIGGER class_offers_choice_rules ON class_offers;
        DROP FUNCTION trg_bid_choice_rules();
        DROP TRIGGER class_offer_requests_rules ON class_offer_requests;
        DROP FUNCTION trg_bid_request_rules();
        DROP FUNCTION bid_block_reason(bigint, bigint, boolean);
        DROP TABLE class_offer_notices;
        DROP INDEX class_offer_requests_instructor_idx;
        DROP TRIGGER class_offer_requests_set_updated_at ON class_offer_requests;
        ALTER TABLE class_offer_requests DROP COLUMN updated_at, DROP COLUMN awarded_notice_at;
        UPDATE class_offer_requests SET status = 'declined' WHERE status IN ('chosen', 'closed');
        ALTER TABLE class_offer_requests DROP CONSTRAINT class_offer_requests_status_check;
        ALTER TABLE class_offer_requests ADD CONSTRAINT class_offer_requests_status_check
          CHECK (status IN ('pending', 'awarded', 'declined', 'withdrawn'));
        DROP INDEX class_offers_status_idx;
        DROP INDEX class_offers_one_open;
        UPDATE class_offers SET status = 'open' WHERE status = 'chosen';
        CREATE UNIQUE INDEX class_offers_one_open ON class_offers (session_id, role) WHERE status = 'open';
        ALTER TABLE class_offers DROP CONSTRAINT class_offers_closed_complete,
                                 DROP CONSTRAINT class_offers_chosen_complete,
                                 DROP CONSTRAINT class_offers_chosen_request_fkey,
                                 DROP COLUMN closed_reason, DROP COLUMN chosen_at, DROP COLUMN chosen_by_user_id,
                                 DROP COLUMN chosen_request_id;
        ALTER TABLE class_offers DROP CONSTRAINT class_offers_status_check;
        ALTER TABLE class_offers ADD CONSTRAINT class_offers_status_check
          CHECK (status IN ('open', 'awarded', 'cancelled'));
        COMMENT ON COLUMN class_offers.status IS NULL;
    """)
