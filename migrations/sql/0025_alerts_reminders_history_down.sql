-- 0025 down: refuses while Enrollware history or team alerts exist, so nothing is lost silently.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM enrollware_history_seats) OR EXISTS (SELECT 1 FROM team_alerts)
     OR EXISTS (SELECT 1 FROM enrollware_name_maps) THEN
    RAISE EXCEPTION '0025 down: Enrollware history, name maps or team alerts exist; remove them first';
  END IF;
END $$;

DROP TABLE enrollware_history_seats;
DROP TABLE enrollware_history_classes;
DROP TABLE enrollware_history_imports;
DROP TABLE enrollware_name_maps;
DROP TABLE team_alerts;

ALTER TABLE instructor_requests DROP COLUMN airtable_problem, DROP COLUMN airtable_written_at;
ALTER TABLE assignments DROP COLUMN last_confirm_reminder_at, DROP COLUMN confirm_reminders_sent;

DELETE FROM role_permissions WHERE permission_code IN ('alerts.view', 'reports.view', 'history.view');
DELETE FROM permissions WHERE code IN ('alerts.view', 'reports.view', 'history.view');

DELETE FROM app_settings WHERE key IN ('community_url', 'unconfirmed_alert_hours', 'confirm_reminder_hours',
  'airtable_instructor_writeback');
