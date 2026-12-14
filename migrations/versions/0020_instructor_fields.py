"""The rest of Airtable's live Instructors table, and the lead status (read only; no instructor sign-ins made).

Revision ID: 0020
Revises: 0019
Created: 2026-12-14

The SQL is migrations/sql/0020_instructor_fields.sql (frozen). Adds the lead status (STATUS "Lead" in Airtable)
and columns for the Instructors fields the engine didn't read yet: STATUS, Employment Type, RCLC name and email,
business and QuickBooks names, address lines, extra contacts, lead source, opt-outs, curriculums and
certifications, AHA details, equipment, insurance, onboarding dates and checks, weekly hours and notes.
"""

from migrations.sqlfile import run_sql, run_sql_file

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

COLUMNS = """
airtable_status
do_not_contact
employment_types
rclc_name
rclc_email
business_name
qb_registered_business_name
quickbooks_vendor
quickbooks_prefix
address_line1
address_line2
additional_emails
additional_phone
website_url
lead_source
lead_source_detail
referral
date_added_on
sms_opt_out
email_opt_out
curriculums
certifications
aha_2025_update_complete
aha_with_nbc
aha_tc_alignment_validated
additional_arc_alignments
certs_per_year
equipment_aed_trainers
equipment_adult_manikins
equipment_adult_bvms
equipment_pediatric_manikins
equipment_pediatric_bvms
equipment_limb_trainers
has_av_equipment
additional_equipment
has_liability_insurance
onboarding_status
onboarding_on
onboarding_approved_on
associate_call_on
handbook_signed_on
onboarding_checks
enrollware_username
max_travel_hours
weekly_hours
location_orphan
desired_monthly_income
contact_status_reason
onboarding_goals
teaching_experience
additional_notes
""".split()


def upgrade() -> None:
    run_sql_file("0020_instructor_fields.sql")


def downgrade() -> None:
    run_sql("DROP INDEX instructors_status_idx;\n"
            "UPDATE instructors SET status = 'onboarding' WHERE status = 'lead';\n"
            "ALTER TABLE instructors DROP CONSTRAINT instructors_status_check;\n"
            "ALTER TABLE instructors ADD CONSTRAINT instructors_status_check "
            "CHECK (status IN ('onboarding', 'active', 'inactive', 'suspended'));\n"
            "ALTER TABLE instructors " + ", ".join(f"DROP COLUMN {c}" for c in COLUMNS) + ";\n"
            "COMMENT ON TABLE instructors IS '[MIRROR: Airtable Instructors] Teaching profile: contact, city areas, "
            "certifications, availability, outreach and removal, as Airtable has them. Linked to a user account "
            "(role \"instructor\") once invited to the portal. Lead vs helper is per class, in assignments.role.';")
