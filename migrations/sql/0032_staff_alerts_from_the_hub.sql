-- 0032 (12/29, build checklist item 6): the Ops Hub sends staff alerts. The engine keeps recording each one
-- (team_alerts, read by the hub through the API and the read-only login) but sends no Teams message or email
-- of its own while this is off.
INSERT INTO app_settings (key, value, description) VALUES
  ('engine_staff_alerts', 'false',
   'Staff alerts: the engine also emails the group and posts urgent ones to Teams (off: the Ops Hub sends them; '
   'the engine only records them).')
ON CONFLICT (key) DO NOTHING;
