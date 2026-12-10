-- 0017: which websites may show the vendor application in a frame (Recruiting settings).
-- Frozen: later edits to db/schema.sql never change what this migration does.
INSERT INTO app_settings (key, value, description) VALUES
  ('vendor_form_embed_sites', '"*"',
   'Websites that may show /become-a-vendor in a frame, separated by spaces (https://example.com, https://*.example.com). * means any website.')
ON CONFLICT (key) DO NOTHING;
