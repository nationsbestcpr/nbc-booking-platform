"""Replacing Enrollware for the Ops Hub.

Revision ID: 0014
Revises: 0013
Created: 2026-12-02

The SQL is migrations/sql/0014_replacing_enrollware.sql (frozen). Adds:
  * sessions.red_cross_class_numbers (the Red Cross class number, CLS) with who set it and when;
  * addons.ships and addon_shipments (the address asked at booking; shipped, carrier, tracking);
  * the card saved at checkout on orders (Stripe customer and payment method, brand, last 4);
  * payment_disputes (card disputes from Stripe);
  * pay_adjustments (extra pay for instructors);
  * permissions class.red_cross_number, shipping.manage, payment.charge_saved_card, pay.adjust.
"""

from migrations.sqlfile import run_sql, run_sql_file

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    run_sql_file("0014_replacing_enrollware.sql")


def downgrade() -> None:
    run_sql("""
        DROP TABLE pay_adjustments;
        DROP TABLE payment_disputes;
        ALTER TABLE orders DROP COLUMN card_saved_at, DROP COLUMN saved_card_last4, DROP COLUMN saved_card_brand,
                           DROP COLUMN saved_payment_method_id;
        DROP TABLE addon_shipments;
        ALTER TABLE addons DROP COLUMN ships;
        ALTER TABLE sessions DROP COLUMN red_cross_numbers_set_by_user_id, DROP COLUMN red_cross_numbers_set_at,
                             DROP COLUMN red_cross_class_numbers;
        DELETE FROM role_permissions WHERE permission_code IN ('class.red_cross_number', 'shipping.manage',
                                                               'payment.charge_saved_card', 'pay.adjust');
        DELETE FROM api_key_permissions WHERE permission_code IN ('class.red_cross_number', 'shipping.manage',
                                                                  'payment.charge_saved_card', 'pay.adjust');
        DELETE FROM permissions WHERE code IN ('class.red_cross_number', 'shipping.manage',
                                               'payment.charge_saved_card', 'pay.adjust');
    """)
