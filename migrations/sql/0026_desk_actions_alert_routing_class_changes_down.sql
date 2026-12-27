-- 0026 down: refuses while class changes or staff group members exist, so nothing is lost silently.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM class_changes) OR EXISTS (SELECT 1 FROM staff_group_members) THEN
    RAISE EXCEPTION '0026 down: class changes or staff group members exist; remove them first';
  END IF;
  IF EXISTS (SELECT 1 FROM team_alerts WHERE kind IN ('roster_missing', 'instructor_drop_after_hours',
                                                     'class_cancelled_location', 'co_instructor_released')
                                          OR desk = 'class_processing') THEN
    RAISE EXCEPTION '0026 down: team alerts of the 0026 kinds exist; remove them first';
  END IF;
  IF EXISTS (SELECT 1 FROM action_tokens WHERE purpose = 'class_change') THEN
    RAISE EXCEPTION '0026 down: class change links exist; remove them first';
  END IF;
END $$;

ALTER TABLE registrations DROP COLUMN attendee_birth_date;

DROP TABLE class_change_seats;
DROP TABLE class_changes;
ALTER TABLE action_tokens DROP CONSTRAINT action_tokens_purpose_check;
ALTER TABLE action_tokens ADD CONSTRAINT action_tokens_purpose_check CHECK (purpose IN (
  'sign_in_link', 'waitlist_offer', 'rebook_choice', 'phone_checkout', 'account_invite'));

DROP TRIGGER assignments_co_leaves ON assignments;
DROP FUNCTION trg_co_instructor_leaves();
DROP TRIGGER assignments_co_opens_room ON assignments;
DROP FUNCTION trg_co_instructor_opens_room();
DROP TRIGGER assignments_co_timing ON assignments;
DROP FUNCTION trg_co_instructor_timing();

ALTER TABLE sessions DROP COLUMN co_cancelled_at, DROP COLUMN cancel_notified_at;
ALTER TABLE assignments DROP COLUMN unassign_reported_by_user_id, DROP COLUMN unassign_reported_at;

DROP TRIGGER refunds_approver_group ON refunds;
DROP FUNCTION trg_refund_approver_group();

ALTER TABLE team_alerts DROP CONSTRAINT team_alerts_desk_check;
ALTER TABLE team_alerts ADD CONSTRAINT team_alerts_desk_check CHECK (desk IN (
  'vendor_relations', 'customer_service', 'va_manager'));
ALTER TABLE team_alerts DROP CONSTRAINT team_alerts_kind_check;
ALTER TABLE team_alerts ADD CONSTRAINT team_alerts_kind_check CHECK (kind IN (
  'instructor_unconfirmed', 'instructor_cant_teach', 'paid_without_seat', 'certificate_late', 'waitlist_skipped'));

DROP TABLE alert_routes;
DROP TABLE staff_group_members;
DROP TABLE staff_groups;

DELETE FROM role_permissions WHERE permission_code IN ('alerts.settings', 'class.change');
DELETE FROM permissions WHERE code IN ('alerts.settings', 'class.change');

DELETE FROM app_settings WHERE key IN ('google_review_url', 'class_survey_url', 'red_cross_support',
  'unconfirmed_list_days', 'roster_missing_hours', 'business_hours', 'co_instructor_cutoff_hours',
  'co_instructor_min_enrollment', 'co_instructor_no_add_hours', 'bring_a_friend_price_cents', 'require_birth_date');
