-- 0036: temporary passwords (12/29, Christopher's testing notes).
-- An account the engine makes for someone (a friend booked a seat for them, a company's contact, a phone booking)
-- gets a temporary password in its first email. must_change = true until they choose their own: every page shows a
-- "Choose your password" window and refuses other changes until then.
ALTER TABLE user_identities ADD COLUMN IF NOT EXISTS must_change boolean NOT NULL DEFAULT false;
COMMENT ON COLUMN user_identities.must_change IS 'A temporary password the engine emailed: the person must choose their own before doing anything else (0036).';
