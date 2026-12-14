-- 0020: the engine reads the rest of Airtable's live Instructors table (12/14). Read only: nothing is written to
-- Airtable, and no sign-in accounts are made for instructors (an admin still gives an account the instructor role).
-- Frozen: later edits to db/schema.sql never change what this migration does.

-- STATUS "Lead" (a recruiting lead in the Instructors table, not yet an instructor) gets its own status, so nothing
-- that works with active or onboarding instructors (bids, the portal, test accounts) picks up the leads.
ALTER TABLE instructors DROP CONSTRAINT instructors_status_check;
ALTER TABLE instructors ADD CONSTRAINT instructors_status_check
  CHECK (status IN ('onboarding', 'active', 'inactive', 'suspended', 'lead'));

ALTER TABLE instructors
  ADD COLUMN airtable_status           text,
  ADD COLUMN do_not_contact            boolean NOT NULL DEFAULT false,
  ADD COLUMN employment_types          text[] NOT NULL DEFAULT '{}',
  ADD COLUMN rclc_name                 text,
  ADD COLUMN rclc_email                citext,
  ADD COLUMN business_name             text,
  ADD COLUMN qb_registered_business_name text,
  ADD COLUMN quickbooks_vendor         text,
  ADD COLUMN quickbooks_prefix         text,
  ADD COLUMN address_line1             text,
  ADD COLUMN address_line2             text,
  ADD COLUMN additional_emails         text,
  ADD COLUMN additional_phone          text,
  ADD COLUMN website_url               text,
  ADD COLUMN lead_source               text,
  ADD COLUMN lead_source_detail        text,
  ADD COLUMN referral                  text,
  ADD COLUMN date_added_on             date,
  ADD COLUMN sms_opt_out               boolean NOT NULL DEFAULT false,
  ADD COLUMN email_opt_out             boolean NOT NULL DEFAULT false,
  ADD COLUMN curriculums               text[] NOT NULL DEFAULT '{}',
  ADD COLUMN certifications            text[] NOT NULL DEFAULT '{}',
  ADD COLUMN aha_2025_update_complete  boolean,
  ADD COLUMN aha_with_nbc              boolean,
  ADD COLUMN aha_tc_alignment_validated boolean,
  ADD COLUMN additional_arc_alignments text,
  ADD COLUMN certs_per_year            integer CHECK (certs_per_year >= 0),
  ADD COLUMN equipment_aed_trainers    integer CHECK (equipment_aed_trainers >= 0),
  ADD COLUMN equipment_adult_manikins  integer CHECK (equipment_adult_manikins >= 0),
  ADD COLUMN equipment_adult_bvms      integer CHECK (equipment_adult_bvms >= 0),
  ADD COLUMN equipment_pediatric_manikins integer CHECK (equipment_pediatric_manikins >= 0),
  ADD COLUMN equipment_pediatric_bvms  integer CHECK (equipment_pediatric_bvms >= 0),
  ADD COLUMN equipment_limb_trainers   integer CHECK (equipment_limb_trainers >= 0),
  ADD COLUMN has_av_equipment          boolean,
  ADD COLUMN additional_equipment      text,
  ADD COLUMN has_liability_insurance   boolean,
  ADD COLUMN onboarding_status         text[] NOT NULL DEFAULT '{}',
  ADD COLUMN onboarding_on             date,
  ADD COLUMN onboarding_approved_on    date,
  ADD COLUMN associate_call_on         date,
  ADD COLUMN handbook_signed_on        date,
  ADD COLUMN onboarding_checks         text[] NOT NULL DEFAULT '{}',
  ADD COLUMN enrollware_username       text,
  ADD COLUMN max_travel_hours          text,
  ADD COLUMN weekly_hours              jsonb,
  ADD COLUMN location_orphan           boolean NOT NULL DEFAULT false,
  ADD COLUMN desired_monthly_income    text,
  ADD COLUMN contact_status_reason     text,
  ADD COLUMN onboarding_goals          text,
  ADD COLUMN teaching_experience       text,
  ADD COLUMN additional_notes          text;

COMMENT ON TABLE instructors IS '[MIRROR: Airtable Instructors] Teaching profile: contact, city areas, certifications, availability, outreach and removal, onboarding, equipment and QuickBooks details, as Airtable has them (status lead = a recruiting lead, not yet an instructor). Linked to a user account (role "instructor") only when an admin gives an account the instructor role. Lead vs helper is per class, in assignments.role.';
CREATE INDEX instructors_status_idx ON instructors (status) WHERE source_deleted_at IS NULL;
