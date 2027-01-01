-- =============================================================================
-- NBC Booking Engine — PostgreSQL schema (v1)
-- =============================================================================
-- Target: PostgreSQL 16 (Replit PostgreSQL). Extensions: citext, pg_trgm,
-- btree_gist. Load into an empty database:  psql "$DATABASE_URL" -f db/schema.sql
--
-- How to read this file
--   Every table carries a COMMENT tag saying who owns its data:
--     [OWNED]     The booking engine is the system of record.
--     [MIRROR]    Copied from another platform (named) for speed, integrity or
--                 rate-limit reasons. Never edited here except by the sync.
--     [SNAPSHOT]  Copied once at a moment in time and then frozen on purpose
--                 (price paid, details as entered, terms accepted).
--     [LEDGER]    Engine bookkeeping for integrations (queues, webhooks, runs).
--   Columns named *_id that hold text are external IDs (Stripe, GHL,
--   Airtable, Entra). The engine stores the ID, not the external object.
--   See docs/source-of-truth.md for the platform-by-platform reasoning.
--
-- Conventions
--   * bigint identity primary keys; public_id uuid on anything that leaves the
--     building (URLs, Stripe metadata, email links) so internal ids are never
--     guessable.
--   * Money is integer cents (USD). Times are timestamptz (UTC); every place a
--     local time matters carries the IANA time zone alongside.
--   * Status columns are text + CHECK (easy to extend in a migration).
--   * Nothing that a source platform deletes is hard-deleted here: mirrored
--     rows get source_deleted_at so history (registrations) stays valid.
--   * Live and test data never share a database: staging and production are
--     separate databases with their own Stripe mode and GHL sub-account.
-- =============================================================================

BEGIN;

CREATE EXTENSION IF NOT EXISTS citext;      -- case-insensitive emails
CREATE EXTENSION IF NOT EXISTS pg_trgm;     -- fuzzy CS search on names/emails/phones
CREATE EXTENSION IF NOT EXISTS btree_gist;  -- exclusion constraints (room / instructor clashes)

-- -----------------------------------------------------------------------------
-- Helpers
-- -----------------------------------------------------------------------------
CREATE FUNCTION set_updated_at() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  NEW.updated_at := now();
  RETURN NEW;
END $$;

-- Registration statuses that occupy a seat (a pending registration's seat is
-- counted through its seat_hold instead, so it is not listed here).
CREATE FUNCTION is_seat_consuming(p_status text) RETURNS boolean
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
  SELECT p_status IN ('awaiting_payment', 'confirmed', 'completed', 'no_show')
$$;


-- =============================================================================
-- 1. ACCOUNTS, ROLES AND PERMISSIONS
-- =============================================================================
-- Everyone who signs in has one user account: customers, instructors and
-- office staff alike. There is one sign-in page; the account's roles decide
-- what the person sees, so nobody picks a role when signing in.
--   * Four roles, one per account (0022): Superadmin (admin), Customer service,
--     Instructor and Student. Older roles are kept only as retired history.
--   * A customer account is a student from the start (role 'student'); a paid
--     seat under their email also makes a roleless account a student.
--   * Instructor and staff roles are only ever granted by an admin, and replace
--     whatever role the account held. Instructor and staff accounts never
--     become students: they book with a separate student account. Someone who
--     signs up or applies "as an instructor" holds no role until ops verifies them.
-- Booking online needs an account (orders.buyer_user_id); staff can still book
-- for someone without one (phone / invoice orders).
-- Lead / helper (co-) instructor and certified helper are NOT roles: they are
-- the job an instructor holds in one class (assignments.role), for that class only.

CREATE TABLE user_accounts (
  id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id         uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  email             citext NOT NULL UNIQUE,
  display_name      text NOT NULL,
  status            text NOT NULL DEFAULT 'invited'
                      CHECK (status IN ('invited', 'active', 'suspended', 'deactivated')),
  -- What they told us at sign-up. Grants nothing by itself.
  signup_intent     text CHECK (signup_intent IN ('student', 'instructor')),
  person_id         bigint,                 -- their GHL-mirrored contact once they book (FK added after people)
  email_verified_at timestamptz,
  last_sign_in_at   timestamptz,
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now(),
  -- 0043: birth month and year, asked once when the account is set up (the roster's Under 18 flag).
  birth_year        smallint CONSTRAINT user_accounts_birth_year CHECK (birth_year BETWEEN 1900 AND 2100),
  birth_month       smallint CONSTRAINT user_accounts_birth_month CHECK (birth_month BETWEEN 1 AND 12),
  CONSTRAINT user_accounts_birth_both CHECK ((birth_year IS NULL) = (birth_month IS NULL))
);
COMMENT ON TABLE user_accounts IS '[OWNED] One row per person who can sign in: customer, instructor or staff. Roles say what they may do.';

-- How an account signs in: email + password, Google, Microsoft (personal or
-- work account), or a one-time emailed link (later). One account may have several.
CREATE TABLE user_identities (
  id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  user_account_id   bigint NOT NULL REFERENCES user_accounts (id) ON DELETE CASCADE,
  provider          text NOT NULL CHECK (provider IN ('password', 'microsoft', 'google', 'email_link')),
  subject           text NOT NULL,          -- lower-cased email, the Entra object id, or Google's account id
  -- Salted scrypt hash (password provider only). The password itself is never stored.
  password_hash     text,
  password_changed_at timestamptz,
  failed_attempts   integer NOT NULL DEFAULT 0 CHECK (failed_attempts >= 0),
  locked_until      timestamptz,
  tenant_id         uuid,                   -- Entra tenant (microsoft only)
  first_used_at     timestamptz,
  last_used_at      timestamptz,
  created_at        timestamptz NOT NULL DEFAULT now(),
  -- A temporary password the engine emailed (0036): they choose their own before doing anything else.
  must_change       boolean NOT NULL DEFAULT false,
  UNIQUE (provider, subject),
  UNIQUE (user_account_id, provider),
  CHECK (provider <> 'microsoft' OR tenant_id IS NOT NULL),
  CHECK ((provider = 'password') = (password_hash IS NOT NULL)),
  CHECK (provider = 'microsoft' OR subject = lower(subject))
);
COMMENT ON TABLE user_identities IS '[OWNED / REF: Entra ID] Sign-in methods bound to an account. Passwords only as salted hashes.';
COMMENT ON COLUMN user_identities.must_change IS 'A temporary password the engine emailed: the person must choose their own before doing anything else (0036).';

CREATE TABLE roles (
  code              text PRIMARY KEY CHECK (code ~ '^[a-z][a-z_]*$'),
  name              text NOT NULL,
  description       text NOT NULL,
  dashboard_key     text NOT NULL,          -- which dashboard this role opens
  sign_in_method    text NOT NULL CHECK (sign_in_method IN ('password', 'microsoft', 'email_link')),
  is_staff          boolean NOT NULL DEFAULT false,   -- office roles (granted by an admin only)
  is_self_service   boolean NOT NULL DEFAULT false,   -- granted automatically (user, student)
  grants_all        boolean NOT NULL DEFAULT false,   -- admin: every permission, including future ones
  is_scopable       boolean NOT NULL DEFAULT false,   -- may be limited to one city area
  sort_order        integer NOT NULL DEFAULT 0,
  is_retired        boolean NOT NULL DEFAULT false,   -- kept for history only: grants nothing, can't be given (0022)
  is_service        boolean NOT NULL DEFAULT false    -- 0031: only a connected tool's own account (the Ops Hub)
);
COMMENT ON COLUMN roles.is_service IS
  'Only a connected tool''s own account holds it (0031): never given to a person, never used to sign in.';
COMMENT ON TABLE roles IS '[OWNED] The roles people can hold, each with its own dashboard.';

CREATE TABLE permissions (
  code              text PRIMARY KEY CHECK (code ~ '^[a-z_]+(\.[a-z_]+)+$'),  -- 'booking.transfer'
  area              text NOT NULL,          -- grouping for the admin screen
  description       text NOT NULL,
  own_records_only  boolean NOT NULL DEFAULT false   -- instructor permissions: only their own classes/pay
);
COMMENT ON TABLE permissions IS '[OWNED] Every action or screen that is access-controlled.';

CREATE TABLE role_permissions (
  role_code         text NOT NULL REFERENCES roles (code) ON DELETE CASCADE,
  permission_code   text NOT NULL REFERENCES permissions (code) ON DELETE CASCADE,
  PRIMARY KEY (role_code, permission_code)
);
COMMENT ON TABLE role_permissions IS '[OWNED] Which permissions each role grants.';

CREATE TABLE user_roles (
  id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  user_account_id      bigint NOT NULL REFERENCES user_accounts (id) ON DELETE CASCADE,
  role_code            text NOT NULL REFERENCES roles (code),
  scope_metro_id       bigint,              -- null = all city areas (FK added after metros)
  granted_by_user_id   bigint REFERENCES user_accounts (id),
  granted_at           timestamptz NOT NULL DEFAULT now(),
  revoked_at           timestamptz,
  revoked_by_user_id   bigint REFERENCES user_accounts (id),
  CHECK (revoked_at IS NULL OR revoked_by_user_id IS NOT NULL)
);
CREATE UNIQUE INDEX user_roles_one_live ON user_roles (user_account_id, role_code, COALESCE(scope_metro_id, 0))
  WHERE revoked_at IS NULL;
CREATE INDEX user_roles_account_idx ON user_roles (user_account_id) WHERE revoked_at IS NULL;
COMMENT ON TABLE user_roles IS '[OWNED] Role grants, optionally limited to one city area. Revoked grants are kept for history.';

-- Does this account hold this permission (in this city area, if given)?
-- A grant limited to one city area never satisfies an all-areas check.
CREATE FUNCTION user_has_permission(p_user_id bigint, p_permission text, p_metro_id bigint DEFAULT NULL)
RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT EXISTS (
    SELECT 1
      FROM user_accounts a
      JOIN user_roles ur ON ur.user_account_id = a.id AND ur.revoked_at IS NULL
      JOIN roles r       ON r.code = ur.role_code
     WHERE a.id = p_user_id
       AND a.status = 'active'
       AND (ur.scope_metro_id IS NULL OR ur.scope_metro_id = p_metro_id)
       AND (r.grants_all OR EXISTS (SELECT 1 FROM role_permissions rp
                                     WHERE rp.role_code = r.code AND rp.permission_code = p_permission))
  )
$$;

-- Everything an account may do, for building its menus and dashboards.
CREATE VIEW user_effective_permissions AS
SELECT DISTINCT ur.user_account_id, p.code AS permission_code, ur.scope_metro_id, p.own_records_only
FROM user_roles ur
JOIN user_accounts a ON a.id = ur.user_account_id AND a.status = 'active'
JOIN roles r ON r.code = ur.role_code
JOIN permissions p ON r.grants_all
                   OR EXISTS (SELECT 1 FROM role_permissions rp WHERE rp.role_code = r.code AND rp.permission_code = p.code)
WHERE ur.revoked_at IS NULL;

-- Role grants made by a person (granted_by / revoked_by set) are checked here:
--   * the person needs 'user.manage' in all city areas;
--   * only someone holding an all-permissions role (admin) can grant or revoke one;
--   * 'user' and 'student' are granted automatically, never by a person.
-- Grants with no person (sign-up, a paid seat, the first-admin set-up command)
-- are system grants and pass.
CREATE FUNCTION trg_user_roles_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  v_actor bigint;
  v_role  roles%ROWTYPE;
BEGIN
  IF TG_OP = 'INSERT' THEN
    v_actor := NEW.granted_by_user_id;
  ELSIF OLD.revoked_at IS NULL AND NEW.revoked_at IS NOT NULL THEN
    IF current_setting('nbc.role_swap', true) = 'on' THEN
      RETURN NEW;                       -- revoked by a role swap: the grant itself was checked
    END IF;
    v_actor := NEW.revoked_by_user_id;
  ELSE
    RETURN NEW;
  END IF;
  IF v_actor IS NULL THEN
    RETURN NEW;
  END IF;
  SELECT * INTO v_role FROM roles WHERE code = NEW.role_code;
  IF v_role.is_self_service THEN
    RAISE EXCEPTION 'role % is granted automatically, not by a person', NEW.role_code
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT user_has_permission(v_actor, 'user.manage') THEN
    RAISE EXCEPTION 'user % lacks permission user.manage', v_actor
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF v_role.grants_all AND NOT EXISTS (
       SELECT 1 FROM user_roles ur
         JOIN roles r ON r.code = ur.role_code
         JOIN user_accounts a ON a.id = ur.user_account_id
        WHERE ur.user_account_id = v_actor AND ur.revoked_at IS NULL
          AND r.grants_all AND a.status = 'active') THEN
    RAISE EXCEPTION 'only an admin can grant or revoke role %', NEW.role_code
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER user_roles_guard BEFORE INSERT OR UPDATE OF revoked_at ON user_roles
  FOR EACH ROW EXECUTE FUNCTION trg_user_roles_guard();

-- One role per account, enforced on every grant: a retired role can't be given; Student is never added to an
-- account that already holds another role (instructors and staff book with a separate student account); any
-- other grant replaces the account's current role. The same role in another city is allowed.
CREATE FUNCTION trg_user_roles_one_role() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v_role roles%ROWTYPE;
BEGIN
  SELECT * INTO v_role FROM roles WHERE code = NEW.role_code;
  IF v_role.is_retired THEN
    RAISE EXCEPTION 'role % is retired', NEW.role_code USING ERRCODE = 'check_violation';
  END IF;
  IF EXISTS (SELECT 1 FROM user_roles WHERE user_account_id = NEW.user_account_id AND revoked_at IS NULL
                AND role_code <> NEW.role_code) THEN
    IF v_role.is_self_service THEN
      RETURN NULL;
    END IF;
    PERFORM set_config('nbc.role_swap', 'on', true);
    UPDATE user_roles SET revoked_at = now(),
           revoked_by_user_id = coalesce(NEW.granted_by_user_id, NEW.user_account_id)
     WHERE user_account_id = NEW.user_account_id AND revoked_at IS NULL AND role_code <> NEW.role_code;
    PERFORM set_config('nbc.role_swap', 'off', true);
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER user_roles_one_role BEFORE INSERT ON user_roles
  FOR EACH ROW EXECUTE FUNCTION trg_user_roles_one_role();

-- One key per calling tool. Only a hash of the secret part is stored; the key
-- is shown once when it is made. A call also names the staff member it is for
-- (X-Acting-User): it runs with that person's roles, limited to the key's
-- permissions, so every rule about cities, refunds and extra seats still holds.
CREATE TABLE api_keys (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  name                text NOT NULL CHECK (btrim(name) <> ''),
  prefix              text NOT NULL UNIQUE CHECK (prefix ~ '^[a-z0-9]{8}$'),
  secret_hash         bytea NOT NULL,
  created_by_user_id  bigint NOT NULL REFERENCES user_accounts (id),
  created_at          timestamptz NOT NULL DEFAULT now(),
  expires_at          timestamptz,
  last_used_at        timestamptz,
  revoked_at          timestamptz,
  revoked_by_user_id  bigint REFERENCES user_accounts (id),
  CHECK (revoked_at IS NULL OR revoked_by_user_id IS NOT NULL)
);
COMMENT ON TABLE api_keys IS '[OWNED] Keys other tools (the NBC Ops Hub) use to call /api/v1. Only a hash of the secret is kept.';

-- What each key may do: a subset of the permissions (and never more than the
-- staff member named on the call holds).
CREATE TABLE api_key_permissions (
  api_key_id       bigint NOT NULL REFERENCES api_keys (id) ON DELETE CASCADE,
  permission_code  text NOT NULL REFERENCES permissions (code),
  PRIMARY KEY (api_key_id, permission_code)
);
COMMENT ON TABLE api_key_permissions IS '[OWNED] The permissions an API key may use.';

-- Only someone with api_key.manage makes or switches off a key.
CREATE FUNCTION trg_api_keys_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v_actor bigint;
BEGIN
  IF TG_OP = 'INSERT' THEN
    v_actor := NEW.created_by_user_id;
  ELSIF OLD.revoked_at IS NULL AND NEW.revoked_at IS NOT NULL THEN
    v_actor := NEW.revoked_by_user_id;
  ELSE
    RETURN NEW;
  END IF;
  IF NOT user_has_permission(v_actor, 'api_key.manage') THEN
    RAISE EXCEPTION 'user % lacks permission api_key.manage', v_actor USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER api_keys_guard BEFORE INSERT OR UPDATE OF revoked_at ON api_keys
  FOR EACH ROW EXECUTE FUNCTION trg_api_keys_guard();

-- Someone must always be able to manage the system: revoking an admin role or
-- switching off an admin's account is refused if no other active admin is left.
CREATE FUNCTION trg_keep_an_admin() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_TABLE_NAME = 'user_roles' THEN
    IF NOT (SELECT grants_all FROM roles WHERE code = OLD.role_code) THEN
      RETURN NULL;
    END IF;
  ELSIF NOT EXISTS (SELECT 1 FROM user_roles ur JOIN roles r ON r.code = ur.role_code
                     WHERE ur.user_account_id = OLD.id AND ur.revoked_at IS NULL AND r.grants_all) THEN
    RETURN NULL;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM user_roles ur
                   JOIN roles r ON r.code = ur.role_code
                   JOIN user_accounts a ON a.id = ur.user_account_id
                  WHERE ur.revoked_at IS NULL AND r.grants_all AND a.status = 'active') THEN
    RAISE EXCEPTION 'at least one active admin must remain'
      USING ERRCODE = 'restrict_violation';
  END IF;
  RETURN NULL;
END $$;
CREATE TRIGGER user_roles_keep_an_admin AFTER UPDATE OF revoked_at ON user_roles
  FOR EACH ROW WHEN (OLD.revoked_at IS NULL AND NEW.revoked_at IS NOT NULL)
  EXECUTE FUNCTION trg_keep_an_admin();
CREATE TRIGGER user_accounts_keep_an_admin AFTER UPDATE OF status ON user_accounts
  FOR EACH ROW WHEN (OLD.status = 'active' AND NEW.status <> 'active')
  EXECUTE FUNCTION trg_keep_an_admin();


-- =============================================================================
-- 1b. SETTINGS AND POLICIES
-- =============================================================================

CREATE TABLE app_settings (
  key                 text PRIMARY KEY,
  value               jsonb NOT NULL,
  description         text NOT NULL,
  updated_by_user_id bigint REFERENCES user_accounts (id),
  updated_at          timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE app_settings IS '[OWNED] Tunable business numbers (hold minutes, offer window, break-even inputs, alert days, GHL custom field ids). Changing one is a data change, not a deploy.';

CREATE TABLE policy_versions (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind            text NOT NULL CHECK (kind IN (
                    'booking_terms',          -- standard class terms shown at checkout
                    'instructor_course_terms',-- Instructor Training terms
                    'refund_transfer_rules',  -- machine-readable windows and fees for the console
                    'waitlist_terms',         -- 2-hour window, "Offer expired" rule
                    'sms_consent',            -- exact consent wording
                    'privacy_notice',
                    'cookie_notice')),
  version         text NOT NULL,
  title           text NOT NULL,
  body_markdown   text NOT NULL,
  rules           jsonb,              -- e.g. {"refund_full_days_before":7,"free_transfer_hours_before":24,...}
  effective_from  timestamptz NOT NULL,
  effective_to    timestamptz,
  approved_by     text,               -- e.g. 'Jennifer, 2026-10-14'
  created_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (kind, version),
  CHECK (effective_to IS NULL OR effective_to > effective_from)
);
COMMENT ON TABLE policy_versions IS '[OWNED] Versioned terms and refund/transfer rules. Orders, waitlist entries and consents point at the exact version the customer accepted.';


-- =============================================================================
-- 2. CATALOG  (mirrored from Airtable NBC Master Base)
-- =============================================================================

-- Registry of every Airtable record the sync maps. Only a hash of the
-- requested fields is kept (no raw copy): the mapped tables below are the one
-- mirror, and private fields such as access codes live only in the *_private
-- tables. The sync requests only the fields the engine needs, so rental fees,
-- POC payments, tracker approvals etc. never leave Airtable.
CREATE TABLE airtable_records (
  record_id            text PRIMARY KEY,                 -- 'rec...' (globally unique)
  base_id              text NOT NULL,
  table_name           text NOT NULL,                    -- 'Class Schedule', 'Master Locations', 'Course Master'
  fields_hash          bytea NOT NULL,                   -- skip unchanged records cheaply
  airtable_created_at  timestamptz,
  first_seen_at        timestamptz NOT NULL DEFAULT now(),
  last_seen_at         timestamptz NOT NULL DEFAULT now(),
  last_changed_at      timestamptz NOT NULL DEFAULT now(),
  source_deleted_at    timestamptz
);
CREATE INDEX airtable_records_table_idx ON airtable_records (table_name, last_seen_at);
COMMENT ON TABLE airtable_records IS '[LEDGER: Airtable] Which Airtable records the sync has seen, with a hash for change detection and deletion tracking. No field values.';

CREATE TABLE metros (
  id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  slug                 text NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$'),  -- 'richmond-va'
  name                 text NOT NULL,                     -- 'Richmond'
  state_code           char(2) NOT NULL CHECK (state_code ~ '^[A-Z]{2}$'),
  market_code          text NOT NULL UNIQUE,              -- MARKET token in the GHL opportunity name
  time_zone            text NOT NULL,                     -- IANA, e.g. 'America/New_York'
  is_hub               boolean NOT NULL DEFAULT false,    -- DFW and Richmond: 1-week first right of refusal
  booking_system       text NOT NULL DEFAULT 'enrollware'
                         CHECK (booking_system IN ('enrollware', 'engine')),
  cutover_at           timestamptz,                       -- when new bookings moved to the engine
  is_active            boolean NOT NULL DEFAULT true,
  airtable_record_id   text UNIQUE REFERENCES airtable_records (record_id),
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  CHECK (booking_system = 'enrollware' OR cutover_at IS NOT NULL),
  is_virtual           boolean NOT NULL DEFAULT false        -- 0033: the built-in city "Online" (one only)
);
CREATE UNIQUE INDEX metros_one_virtual ON metros ((true)) WHERE is_virtual;
COMMENT ON TABLE metros IS '[MIRROR: Airtable + OWNED cutover state] A metro is on Enrollware or the engine, never both.';

ALTER TABLE user_roles
  ADD CONSTRAINT user_roles_scope_metro_fk FOREIGN KEY (scope_metro_id) REFERENCES metros (id);

CREATE TABLE sites (
  id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  metro_id              bigint NOT NULL REFERENCES metros (id),
  slug                  text NOT NULL CHECK (slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$'),  -- 'henrico'
  name                  text NOT NULL,                    -- 'Henrico (Three Chopt)'
  address_line1         text NOT NULL,
  address_line2         text,                             -- suite
  city                  text NOT NULL,
  state_code            char(2) NOT NULL CHECK (state_code ~ '^[A-Z]{2}$'),
  postal_code           text NOT NULL,
  country_code          char(2) NOT NULL DEFAULT 'US',
  latitude              numeric(9,6) CHECK (latitude BETWEEN -90 AND 90),
  longitude             numeric(9,6) CHECK (longitude BETWEEN -180 AND 180),
  time_zone             text NOT NULL,
  parking_notes_public  text,                             -- safe for public pages
  directions_public     text,                             -- which door / suite, public
  image_url             text,                             -- Event structured-data image
  is_active             boolean NOT NULL DEFAULT true,
  airtable_record_id    text UNIQUE REFERENCES airtable_records (record_id),
  source_synced_at      timestamptz,
  source_deleted_at     timestamptz,
  created_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now(),
  UNIQUE (metro_id, slug),
  UNIQUE (id, metro_id),                                  -- target of sessions' composite FK
  is_virtual            boolean NOT NULL DEFAULT false      -- 0033: the built-in "Online (Zoom)" location (one only)
);
CREATE UNIQUE INDEX sites_one_virtual ON sites ((true)) WHERE is_virtual;
COMMENT ON TABLE sites IS '[MIRROR: Airtable Master Locations] Public venue details only. Private details are in site_private_details.';

-- Private fields are physically separate so a public page query cannot
-- select them by accident.
CREATE TABLE site_private_details (
  site_id              bigint PRIMARY KEY REFERENCES sites (id) ON DELETE CASCADE,
  access_code          text,
  access_instructions  text,
  poc_name             text,
  poc_phone            text,
  poc_email            citext,
  emergency_contact    text,
  updated_at           timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE site_private_details IS '[MIRROR: Airtable Master Locations] Class-packet data: access code, POC, emergency contact. Signed-in instructor portal and console only; never public pages.';

CREATE TABLE course_families (
  id                     smallint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  code                   text NOT NULL UNIQUE,            -- 'FA_CPR_AED', 'BLS', 'IT'
  name                   text NOT NULL,
  slug                   text NOT NULL UNIQUE,            -- URL segment: 'bls'
  one_instructor_max     integer NOT NULL CHECK (one_instructor_max > 0),  -- 12 / 9 / 6
  min_students_to_run    integer CHECK (min_students_to_run > 0),          -- IT: 5
  default_duration_min   integer CHECK (default_duration_min > 0),
  airtable_group_key     text UNIQUE,                     -- Course Master "Concurrent Group Key"
  image_url              text,                            -- Event structured-data image
  created_at             timestamptz NOT NULL DEFAULT now(),
  updated_at             timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE course_families IS '[MIRROR: Airtable Course Master] A seat pool. Every product in a family sells from the same session seats (A&P and Adult share FA/CPR/AED).';

CREATE TABLE rooms (
  id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  site_id              bigint NOT NULL REFERENCES sites (id),
  name                 text NOT NULL DEFAULT 'Main',
  max_student_count    integer NOT NULL CHECK (max_student_count > 0),  -- caps co-instructor raises
  is_active            boolean NOT NULL DEFAULT true,
  airtable_record_id   text UNIQUE REFERENCES airtable_records (record_id),
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  UNIQUE (site_id, name),
  UNIQUE (id, site_id)                                    -- target of sessions' composite FK
);
COMMENT ON TABLE rooms IS '[MIRROR: Airtable Master Locations] Physical rooms. Max Student Count decides co-instructor vs one-instructor location.';

-- Which course families a room can host (Our Lady of Lourdes: no IT room).
-- Enforced only for rooms that have rows here: a room with no rows may host any family.
CREATE TABLE room_course_families (
  room_id           bigint NOT NULL REFERENCES rooms (id) ON DELETE CASCADE,
  course_family_id  smallint NOT NULL REFERENCES course_families (id),
  PRIMARY KEY (room_id, course_family_id)
);
COMMENT ON TABLE room_course_families IS '[MIRROR: Airtable] Course families a room is equipped for.';

CREATE TABLE products (
  id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  course_family_id      smallint NOT NULL REFERENCES course_families (id),
  code                  text NOT NULL UNIQUE,             -- 'AP_FACPRAED_BLENDED'
  name                  text NOT NULL,                    -- 'Adult & Pediatric FA/CPR/AED – Blended'
  short_name            text NOT NULL,                    -- 'A&P', 'Adult', 'BLS', 'IT'
  delivery_mode         text NOT NULL CHECK (delivery_mode IN ('blended', 'classroom', 'virtual')),  -- 0033: virtual
  ghl_course_code       text NOT NULL,                    -- COURSE token in the opportunity name
  base_price_cents      integer NOT NULL CHECK (base_price_cents >= 0),
  stripe_product_id     text UNIQUE,                      -- 'prod_...'
  stripe_price_id       text UNIQUE,                      -- 'price_...' for base_price_cents
  stripe_price_amount_cents integer,                      -- what that Stripe price charges (Stripe prices can't be edited)
  requires_prerequisites boolean NOT NULL DEFAULT false,  -- Instructor Training
  is_refundable         boolean NOT NULL DEFAULT true,
  sort_order            integer NOT NULL DEFAULT 0,
  is_active             boolean NOT NULL DEFAULT true,
  airtable_record_id    text UNIQUE REFERENCES airtable_records (record_id),
  created_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now(),
  UNIQUE (id, course_family_id, delivery_mode),          -- target of composite FKs
  CHECK (stripe_price_id IS NULL OR stripe_price_amount_cents = base_price_cents)
);
COMMENT ON TABLE products IS '[MIRROR: Airtable Course Master + REF: Stripe product/price ids] What a customer buys. Each maps to one course family (seat pool).';


-- =============================================================================
-- 3. SESSIONS (classes) AND SEAT INVENTORY
-- =============================================================================

CREATE TABLE sessions (
  id                        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id                 uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  metro_id                  bigint NOT NULL REFERENCES metros (id),    -- denormalised for search
  site_id                   bigint NOT NULL REFERENCES sites (id),
  room_id                   bigint NOT NULL REFERENCES rooms (id),
  course_family_id          smallint NOT NULL REFERENCES course_families (id),
  delivery_mode             text NOT NULL CHECK (delivery_mode IN ('blended', 'classroom', 'virtual')),  -- 0033
  starts_at                 timestamptz NOT NULL,
  ends_at                   timestamptz NOT NULL,
  time_zone                 text NOT NULL,                             -- site's zone at sync time
  local_date                date GENERATED ALWAYS AS ((timezone(time_zone, starts_at))::date) STORED,
  time_range                tstzrange GENERATED ALWAYS AS (tstzrange(starts_at, ends_at, '[)')) STORED,
  slug                      text NOT NULL CHECK (slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$'),  -- '2026-10-10-henrico'; add '-0900' when a site runs two of a course that day
  status                    text NOT NULL DEFAULT 'scheduled'
                              CHECK (status IN ('scheduled', 'cancelled', 'completed')),
  is_published              boolean NOT NULL DEFAULT false,            -- Airtable Status includes "Enrollware"
  airtable_status           text[] NOT NULL DEFAULT '{}',              -- raw multi-select, for transparency
  sales_close_at            timestamptz,                               -- normal registration close
  previous_starts_at        timestamptz,                               -- schema.org previousStartDate
  rescheduled_at            timestamptz,
  cancelled_at              timestamptz,
  cancel_reason             text,
  -- Capacity. Seats available = capacity + overrides − holds − sold − external.
  one_instructor_max        integer NOT NULL CHECK (one_instructor_max > 0),  -- 12 / 9 / 6 at sync
  room_max_student_count    integer NOT NULL CHECK (room_max_student_count > 0),
  capacity                  integer NOT NULL CHECK (capacity >= 0),            -- current class max
  -- Why capacity is what it is. The Airtable sync only resets capacity while
  -- the basis is 'one_instructor'; a co-instructor raise survives syncs.
  capacity_basis            text NOT NULL DEFAULT 'one_instructor'
                              CHECK (capacity_basis IN ('one_instructor', 'co_instructor')),
  -- Waitlist rules depend on this (rules doc §2: room space above the
  -- one-instructor max ≥ break-even). Computed by the engine on sync and on
  -- price changes; see open question in docs/database-architecture.md.
  location_type             text NOT NULL DEFAULT 'one_instructor'
                              CHECK (location_type IN ('one_instructor', 'co_instructor')),
  waitlist_limit            integer NOT NULL DEFAULT 0 CHECK (waitlist_limit >= 0),  -- seats-worth of people who may wait
  overflow_of_session_id    bigint REFERENCES sessions (id),           -- second session opened for a waitlist
  -- Pre-portal instructor names exactly as Airtable has them (display only).
  airtable_lead_instructor  text,
  airtable_co_instructor    text,
  roster_exported_at        timestamptz,                               -- last RCLC roster export
  source_synced_at          timestamptz,
  source_deleted_at         timestamptz,
  created_at                timestamptz NOT NULL DEFAULT now(),
  updated_at                timestamptz NOT NULL DEFAULT now(),
  CHECK (ends_at > starts_at),
  CHECK (capacity <= room_max_student_count),
  CHECK (status <> 'cancelled' OR cancelled_at IS NOT NULL),
  CHECK (overflow_of_session_id IS NULL OR overflow_of_session_id <> id),
  CHECK (location_type = 'co_instructor' OR capacity_basis = 'one_instructor'),
  UNIQUE (id, course_family_id, delivery_mode),                       -- target of composite FKs
  UNIQUE (metro_id, course_family_id, slug),
  -- Room, site and metro must agree.
  FOREIGN KEY (room_id, site_id) REFERENCES rooms (id, site_id),
  FOREIGN KEY (site_id, metro_id) REFERENCES sites (id, metro_id),
  -- A room cannot hold two live classes at once.
  -- 0033: online classes may run at the same time (each instructor has their own Zoom).
  CONSTRAINT sessions_no_room_overlap
    EXCLUDE USING gist (room_id WITH =, time_range WITH &&) WHERE (status <> 'cancelled' AND delivery_mode <> 'virtual'),
  -- 0014: the Red Cross class number(s) (CLS), from the Red Cross class list or typed by staff
  red_cross_class_numbers   text[] NOT NULL DEFAULT '{}',
  red_cross_numbers_set_at  timestamptz,
  red_cross_numbers_set_by_user_id bigint REFERENCES user_accounts (id),
  -- 0026: students and instructors told the class was cancelled; a helper slot released at the cutoff
  cancel_notified_at        timestamptz,
  co_cancelled_at           timestamptz,
  -- 0034: the class-day checklist and "Finalize the Class" (the database refuses a finalize with anything missing)
  roster_verified_at        timestamptz,
  class_over_at             timestamptz,
  finalized_at              timestamptz,
  finalized_by_user_id      bigint REFERENCES user_accounts (id),
  class_notes               text,
  finalize_review           jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX sessions_finalized_idx ON sessions (finalized_at) WHERE finalized_at IS NOT NULL;
CREATE INDEX sessions_search_idx ON sessions (metro_id, course_family_id, starts_at)
  WHERE status = 'scheduled' AND is_published;
CREATE INDEX sessions_site_idx ON sessions (site_id, starts_at);
CREATE INDEX sessions_starts_idx ON sessions (starts_at) WHERE status = 'scheduled';
COMMENT ON TABLE sessions IS '[MIRROR: Airtable Class Schedule + OWNED capacity/status] One physical class: one room, one time, one seat pool. One or several Airtable rows (e.g. concurrent A&P and Adult rows) map to it through session_airtable_records.';

-- Airtable Class Schedule rows → session. One row can carry both A&P and
-- Adult (Price + Companion Price); two concurrent rows can merge into one
-- session (Concurrent Group Key). Write-backs (Instructor Assigned,
-- Co-Instructor, Enrollment Snapshot) and the Sync-now button use this map.
CREATE TABLE session_airtable_records (
  airtable_record_id  text PRIMARY KEY REFERENCES airtable_records (record_id),
  session_id          bigint NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
  created_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX session_airtable_records_session_idx ON session_airtable_records (session_id);
COMMENT ON TABLE session_airtable_records IS '[REF: Airtable] Which Class Schedule records make up each session.';

CREATE TABLE session_private_details (
  session_id           bigint PRIMARY KEY REFERENCES sessions (id) ON DELETE CASCADE,
  access_code          text,                 -- overrides the site's when a class has its own
  instructor_notes     text,
  poc_override         text,
  updated_at           timestamptz NOT NULL DEFAULT now(),
  -- 0033: how students join a virtual class (the booked student and the instructor see it).
  join_url             text CHECK (join_url ~ '^https://[^\s]+$'),
  join_notes           text
);
COMMENT ON TABLE session_private_details IS '[MIRROR: Airtable] Per-class private packet data. Never on public pages.';

-- Products offered at a session, at that session's price. Prices can vary by
-- location (waitlist rules §4), so the price lives here, not only on products.
CREATE TABLE session_products (
  session_id          bigint NOT NULL,
  product_id          bigint NOT NULL,
  course_family_id    smallint NOT NULL,
  delivery_mode       text NOT NULL,
  price_cents         integer NOT NULL CHECK (price_cents >= 0),
  -- A Stripe price may be used only if it charges exactly price_cents;
  -- otherwise checkout sends price_data on the product's stripe_product_id.
  stripe_price_id     text,
  stripe_price_amount_cents integer,
  is_offered          boolean NOT NULL DEFAULT true,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (session_id, product_id),
  FOREIGN KEY (session_id, course_family_id, delivery_mode)
    REFERENCES sessions (id, course_family_id, delivery_mode) ON DELETE CASCADE ON UPDATE CASCADE,
  FOREIGN KEY (product_id, course_family_id, delivery_mode)
    REFERENCES products (id, course_family_id, delivery_mode),
  CHECK (stripe_price_id IS NULL OR stripe_price_amount_cents = price_cents)
);
COMMENT ON TABLE session_products IS '[MIRROR: Airtable Class Schedule/Course Master] Which products a session sells and at what price. Composite FKs guarantee a product is only sold from a session of its own seat pool and delivery mode, and a Stripe price id can never disagree with the displayed price.';

-- Seats taken outside the engine (Enrollware registrations that stay until
-- class day after cutover). They count against capacity.
CREATE TABLE external_seat_reservations (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  session_id    bigint NOT NULL REFERENCES sessions (id),
  source        text NOT NULL DEFAULT 'enrollware' CHECK (source IN ('enrollware', 'manual')),
  external_class_ref text,              -- Enrollware class id
  seats         integer NOT NULL CHECK (seats >= 0),
  counted_at    timestamptz NOT NULL,   -- as-of time of the count
  note          text,
  imported_at   timestamptz NOT NULL DEFAULT now(),
  imported_by_user_id bigint REFERENCES user_accounts (id),
  UNIQUE (session_id, source)
);
COMMENT ON TABLE external_seat_reservations IS '[SNAPSHOT: Enrollware] Seat counts sold in Enrollware before cutover. Counts only; the rosters stay in Enrollware. Recorded even if they overfill a class (they are facts, not engine sales); the engine then sells nothing more and flags it.';

-- Manager-only extra seats over capacity, with a reason.
CREATE TABLE seat_overrides (
  id                     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  session_id             bigint NOT NULL REFERENCES sessions (id),
  seats                  integer NOT NULL CHECK (seats > 0),
  reason                 text NOT NULL CHECK (length(trim(reason)) > 0),
  approved_by_user_id   bigint NOT NULL REFERENCES user_accounts (id),
  revoked_at             timestamptz,
  revoked_by_user_id    bigint REFERENCES user_accounts (id),
  created_at             timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX seat_overrides_session_idx ON seat_overrides (session_id) WHERE revoked_at IS NULL;
COMMENT ON TABLE seat_overrides IS '[OWNED] Manager capacity overrides. Logged, reasoned, revocable.';


-- =============================================================================
-- 4. PEOPLE (students, buyers) — contact details are GHL's
-- =============================================================================

CREATE TABLE people (
  id                     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id              uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  first_name             text NOT NULL,
  last_name              text NOT NULL,
  email                  citext,
  phone_e164             text CHECK (phone_e164 ~ '^\+[1-9][0-9]{7,14}$'),
  ghl_contact_id         text UNIQUE,
  ghl_synced_at          timestamptz,
  ghl_last_message_at    timestamptz,        -- from Inbound/OutboundMessage; drives the console's "new message" marker
  first_order_id         bigint,             -- write-once anchor for Source / first-touch (FK added below)
  merged_into_person_id  bigint REFERENCES people (id),  -- contact merged in GHL
  created_at             timestamptz NOT NULL DEFAULT now(),
  updated_at             timestamptz NOT NULL DEFAULT now(),
  CHECK (email IS NOT NULL OR phone_e164 IS NOT NULL),
  CHECK (merged_into_person_id IS NULL OR merged_into_person_id <> id)
);
CREATE INDEX people_email_idx ON people (email);
CREATE INDEX people_phone_idx ON people (phone_e164);
CREATE INDEX people_phone_trgm ON people USING gin (phone_e164 gin_trgm_ops);
CREATE INDEX people_name_trgm ON people USING gin ((first_name || ' ' || last_name) gin_trgm_ops);
CREATE INDEX people_email_trgm ON people USING gin ((email::text) gin_trgm_ops);
ALTER TABLE user_accounts
  ADD CONSTRAINT user_accounts_person_fk FOREIGN KEY (person_id) REFERENCES people (id);
CREATE INDEX user_accounts_person_idx ON user_accounts (person_id);

COMMENT ON TABLE people IS '[MIRROR: GHL contact core fields + REF ghl_contact_id] One row per student/buyer, linked 1:1 to a GHL contact. GHL is the system of record for contact details; this copy exists so console search and rosters can join to registrations without calling GHL.';


-- =============================================================================
-- 5. ORDERS, HOLDS, CHECKOUT
-- =============================================================================

CREATE TABLE orders (
  id                        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id                 uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  channel                   text NOT NULL CHECK (channel IN (
                              'web', 'phone', 'invoice', 'waitlist_offer', 'transfer_adjustment', 'admin')),
  status                    text NOT NULL DEFAULT 'open' CHECK (status IN (
                              'open',              -- hold active, checkout not finished
                              'awaiting_payment',  -- invoice / PO, seats confirmed on credit
                              'paid',
                              'partially_refunded',
                              'refunded',
                              'expired',           -- hold lapsed unpaid
                              'cancelled')),
  buyer_person_id           bigint REFERENCES people (id),
  -- Buyer details as entered (an employer may buy seats without attending).
  buyer_first_name          text NOT NULL,
  buyer_last_name           text NOT NULL,
  buyer_email               citext NOT NULL,
  buyer_phone_e164          text CHECK (buyer_phone_e164 ~ '^\+[1-9][0-9]{7,14}$'),
  buyer_company             text,
  po_number                 text,
  invoice_due_on            date,
  currency                  char(3) NOT NULL DEFAULT 'USD',
  subtotal_cents            integer NOT NULL DEFAULT 0 CHECK (subtotal_cents >= 0),
  discount_cents            integer NOT NULL DEFAULT 0 CHECK (discount_cents >= 0),
  tax_cents                 integer NOT NULL DEFAULT 0 CHECK (tax_cents >= 0),
  total_cents               integer NOT NULL DEFAULT 0 CHECK (total_cents >= 0),
  amount_paid_cents         integer NOT NULL DEFAULT 0 CHECK (amount_paid_cents >= 0),
  amount_refunded_cents     integer NOT NULL DEFAULT 0 CHECK (amount_refunded_cents >= 0),
  promotion_code            text,               -- code text the customer typed (as Stripe reports it)
  stripe_promotion_code_id  text,               -- 'promo_...'
  stripe_coupon_id          text,
  stripe_customer_id        text,               -- 'cus_...' only if Stripe created one
  stripe_invoice_id         text UNIQUE,        -- 'in_...' for invoice/PO orders
  terms_version_id          bigint REFERENCES policy_versions (id),
  created_by_user_id       bigint REFERENCES user_accounts (id),  -- phone / invoice / admin orders
  -- Ad tracking: one shared event id so browser + server conversions dedupe.
  conversion_event_id       uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  tracking_consent          jsonb,              -- banner state at checkout: {"analytics":true,"ads":false}
  ga_client_id              text,               -- GA4 client id, for the server-side purchase event
  client_ip                 inet,               -- for Meta CAPI; purged after the retention window
  client_user_agent         text,               -- same
  livemode                  boolean NOT NULL,   -- guard against test/live mix-ups
  created_at                timestamptz NOT NULL DEFAULT now(),
  paid_at                   timestamptz,
  expired_at                timestamptz,
  cancelled_at              timestamptz,
  updated_at                timestamptz NOT NULL DEFAULT now(),
  -- The account that booked online (0004; last because it was added later).
  buyer_user_id             bigint REFERENCES user_accounts (id),
  -- A purchase made from an earlier one: a friend's seat added from the
  -- confirmation page (0008).
  parent_order_id           bigint REFERENCES orders (id),
  CHECK (total_cents = subtotal_cents - discount_cents + tax_cents),
  CHECK (amount_refunded_cents <= amount_paid_cents),
  CHECK (status <> 'awaiting_payment' OR invoice_due_on IS NOT NULL),
  CHECK (status <> 'paid' OR paid_at IS NOT NULL),
  CHECK (channel NOT IN ('phone', 'invoice', 'admin') OR created_by_user_id IS NOT NULL),
  CONSTRAINT orders_parent_not_self CHECK (parent_order_id IS NULL OR parent_order_id <> id),
  -- 0014: the card the buyer agreed to save at checkout (the card stays at Stripe; the customer is stripe_customer_id)
  saved_payment_method_id   text,
  saved_card_brand          text,
  saved_card_last4          text,
  card_saved_at             timestamptz,
  -- 0039: an individual books one seat (plus Bring a Friend); a business two or more, with its details
  booking_type text NOT NULL DEFAULT 'individual' CHECK (booking_type IN ('individual', 'business')),
  business_name text CHECK (business_name IS NULL OR length(trim(business_name)) BETWEEN 1 AND 200),
  business_website text CHECK (business_website IS NULL OR length(business_website) <= 300),
  business_employees text CHECK (business_employees IS NULL OR business_employees IN ('1-10', '11-50', '51-200', '201-500', '500+')),
  -- 0041: the buyer's mailing address (laminated cards are mailed here; a virtual kit ships here)
  mail_line1 text,
  mail_line2 text,
  mail_city  text,
  mail_state text,
  mail_zip   text,
  CONSTRAINT orders_business_named CHECK (booking_type <> 'business' OR business_name IS NOT NULL),
  CONSTRAINT orders_mail_state CHECK (mail_state IS NULL OR mail_state ~ '^[A-Z]{2}$'),
  CONSTRAINT orders_mail_zip CHECK (mail_zip IS NULL OR mail_zip ~ '^[0-9]{5}(-[0-9]{4})?$')
);
COMMENT ON COLUMN orders.mail_line1 IS 'The buyer''s mailing address (0041): laminated cards are mailed here and virtual kits ship here. GHL keeps the contact''s own address.';
COMMENT ON COLUMN orders.booking_type IS 'individual (one seat, plus Bring a Friend) or business (two seats or more, with the business''s details) (0039).';
CREATE INDEX orders_buyer_email_idx ON orders (buyer_email);
CREATE INDEX orders_parent_idx ON orders (parent_order_id) WHERE parent_order_id IS NOT NULL;
CREATE INDEX orders_status_idx ON orders (status, created_at);
CREATE INDEX orders_buyer_person_idx ON orders (buyer_person_id);
CREATE INDEX orders_buyer_user_idx ON orders (buyer_user_id);
COMMENT ON TABLE orders IS '[OWNED + REF Stripe ids] One checkout / invoice. Amounts are the engine''s record of what was charged; Stripe holds the card and payment objects.';

ALTER TABLE people
  ADD CONSTRAINT people_first_order_fk FOREIGN KEY (first_order_id) REFERENCES orders (id);

-- First-touch and last-touch attribution captured from the visitor's
-- first-party cookie when the seat was held.
CREATE TABLE order_attribution (
  order_id        bigint NOT NULL REFERENCES orders (id) ON DELETE CASCADE,
  touch           text NOT NULL CHECK (touch IN ('first', 'last')),
  utm_source      text,
  utm_medium      text,
  utm_campaign    text,
  utm_content     text,
  utm_term        text,
  gclid           text,
  gbraid          text,
  wbraid          text,
  fbclid          text,
  fbp             text,
  fbc             text,
  landing_page    text,
  referrer        text,
  touched_at      timestamptz,
  PRIMARY KEY (order_id, touch)
);
CREATE INDEX order_attribution_campaign_idx ON order_attribution (utm_campaign) WHERE touch = 'last';
COMMENT ON TABLE order_attribution IS '[SNAPSHOT] Where the buyer came from, frozen at purchase. Feeds GHL Source fields, Meta CAPI and Google Ads; GA4 keeps the browsing journey.';

CREATE TABLE seat_holds (
  id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id        uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),   -- goes in Stripe metadata
  session_id       bigint NOT NULL REFERENCES sessions (id),
  order_id         bigint REFERENCES orders (id),
  kind             text NOT NULL CHECK (kind IN ('checkout', 'phone_link', 'waitlist_offer')),
  quantity         integer NOT NULL CHECK (quantity > 0),
  status           text NOT NULL DEFAULT 'active'
                     CHECK (status IN ('active', 'converted', 'released', 'expired')),
  expires_at       timestamptz NOT NULL,
  released_at      timestamptz,
  release_reason   text,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  CHECK (kind = 'waitlist_offer' OR order_id IS NOT NULL),
  CHECK (status = 'active' OR released_at IS NOT NULL)
);
CREATE INDEX seat_holds_session_active_idx ON seat_holds (session_id) WHERE status = 'active';
CREATE INDEX seat_holds_expiry_idx ON seat_holds (expires_at) WHERE status = 'active';
CREATE INDEX seat_holds_order_idx ON seat_holds (order_id);
COMMENT ON TABLE seat_holds IS '[OWNED] Temporary seat reservations: 15-minute checkout, phone payment link, 2-hour waitlist offer. Active, unexpired holds count against capacity.';

CREATE TABLE checkout_sessions (
  id                          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  order_id                    bigint NOT NULL REFERENCES orders (id),
  -- Empty only for a page collecting a transfer's price difference (no seat to hold; 0009).
  seat_hold_id                bigint REFERENCES seat_holds (id),
  stripe_checkout_session_id  text NOT NULL UNIQUE,     -- 'cs_...'
  url                         text,
  status                      text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'complete', 'expired')),
  stripe_expires_at           timestamptz NOT NULL,     -- ≥ 30 min (Stripe minimum)
  expired_by_engine_at        timestamptz,              -- engine called expire at 15 min (D2)
  completed_at                timestamptz,
  created_at                  timestamptz NOT NULL DEFAULT now(),
  updated_at                  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX checkout_sessions_order_idx ON checkout_sessions (order_id);
CREATE INDEX checkout_sessions_open_idx ON checkout_sessions (seat_hold_id) WHERE status = 'open';
COMMENT ON TABLE checkout_sessions IS '[REF: Stripe Checkout] Stripe session ids per order attempt, so a webhook can be matched to its hold and the engine can expire it.';


-- =============================================================================
-- 6. WAITLIST
-- =============================================================================

CREATE TABLE waitlist_entries (
  id                     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id              uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  session_id             bigint NOT NULL REFERENCES sessions (id),
  preferred_product_id   bigint NOT NULL,                  -- A&P or Adult
  person_id              bigint REFERENCES people (id),
  first_name             text NOT NULL,
  last_name              text NOT NULL,
  email                  citext NOT NULL,
  phone_e164             text NOT NULL CHECK (phone_e164 ~ '^\+[1-9][0-9]{7,14}$'),
  party_size             integer NOT NULL DEFAULT 1 CHECK (party_size > 0),
  status                 text NOT NULL DEFAULT 'waiting' CONSTRAINT waitlist_entries_status_check CHECK (status IN (
                           'card_pending', 'waiting', 'offered', 'offer_expired', 'card_declined', 'converted', 'removed',
                           'left', 'skipped', 'card_abandoned', 'closed_no_seat')),
  terms_version_id       bigint REFERENCES policy_versions (id),
  sms_consent_id         bigint,                           -- FK added after consent_records
  ghl_opportunity_id     text UNIQUE,                      -- Waitlisted-stage opportunity
  joined_at              timestamptz NOT NULL DEFAULT now(),
  status_changed_at      timestamptz NOT NULL DEFAULT now(),
  no_seat_notice_sent_at timestamptz,
  created_at             timestamptz NOT NULL DEFAULT now(),
  updated_at             timestamptz NOT NULL DEFAULT now(),
  -- 0023: the saved card (Stripe Checkout in setup mode when joining) and who joined.
  buyer_user_id             bigint REFERENCES user_accounts (id),
  stripe_customer_id        text,
  saved_payment_method_id   text,
  saved_card_brand          text,
  saved_card_last4          text,
  card_saved_at             timestamptz,
  card_livemode             boolean,
  setup_checkout_session_id text UNIQUE,
  card_problem              text,
  FOREIGN KEY (session_id, preferred_product_id) REFERENCES session_products (session_id, product_id)
);
-- One live entry per email per class; a removed/closed/left student may rejoin.
CREATE UNIQUE INDEX waitlist_entries_one_live ON waitlist_entries (session_id, email)
  WHERE status IN ('card_pending', 'waiting', 'offered', 'offer_expired', 'card_declined');
CREATE INDEX waitlist_entries_card_pending_idx ON waitlist_entries (status_changed_at) WHERE status = 'card_pending';
CREATE INDEX waitlist_entries_email_idx ON waitlist_entries (email);
CREATE INDEX waitlist_entries_person_idx ON waitlist_entries (person_id);
-- Waitlist order = joined_at, then id.
CREATE INDEX waitlist_queue_idx ON waitlist_entries (session_id, joined_at, id)
  WHERE status IN ('waiting', 'offered');
COMMENT ON TABLE waitlist_entries IS '[OWNED] Waitlist, one shared A&P/Adult list per session (co-instructor locations only). Joining saves a card; a seat freed 24+ hours before class is charged to it and given at once. Entries without a card (staff, imports) get a 2-hour pay link instead.';
COMMENT ON COLUMN waitlist_entries.status IS 'card_pending: joined, card not saved yet (lapses to card_abandoned). card_declined: the card was refused when a seat opened; the place is kept until a new card is saved. left: the student left. skipped: someone in the group already had the course within the same-course limit when a seat opened.';
COMMENT ON COLUMN waitlist_entries.saved_payment_method_id IS 'Stripe payment method saved when joining (Checkout, setup mode). Only Stripe ids, the brand and the last 4 digits are kept.';

-- 0023: everyone in the group, named when joining (position 1 is the person who joined).
CREATE TABLE waitlist_entry_people (
  id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  waitlist_entry_id  bigint NOT NULL REFERENCES waitlist_entries (id) ON DELETE CASCADE,
  position           smallint NOT NULL CHECK (position BETWEEN 1 AND 12),
  first_name         text NOT NULL,
  last_name          text NOT NULL,
  email              citext NOT NULL,
  phone_e164         text CHECK (phone_e164 ~ '^\+[1-9][0-9]{7,14}$'),
  created_at         timestamptz NOT NULL DEFAULT now(),
  UNIQUE (waitlist_entry_id, position),
  UNIQUE (waitlist_entry_id, email)
);
COMMENT ON TABLE waitlist_entry_people IS '[OWNED] The people a waiting-list place is for, named when joining; each gets a seat (and is charged for) when one opens.';

CREATE TABLE waitlist_offers (
  id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id            uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  waitlist_entry_id    bigint NOT NULL REFERENCES waitlist_entries (id),
  offered_session_id   bigint NOT NULL REFERENCES sessions (id),  -- original, or a second session
  seats                integer NOT NULL CHECK (seats > 0),
  trigger              text NOT NULL CHECK (trigger IN ('seat_freed', 'co_instructor_added', 'second_session', 'manual')),
  offered_by_user_id  bigint REFERENCES user_accounts (id),  -- 'manual': CS re-offer after "Offer expired" 
  status               text NOT NULL DEFAULT 'queued'
                         CONSTRAINT waitlist_offers_status_check
                         CHECK (status IN ('queued', 'sent', 'accepted', 'expired', 'withdrawn', 'declined')),
  send_after           timestamptz NOT NULL,      -- 8 AM–6 PM class local time
  sent_at              timestamptz,
  expires_at           timestamptz,               -- 2-hour hold from sending, or the cut-off; null for second-session links
  seat_hold_id         bigint UNIQUE REFERENCES seat_holds (id),
  order_id             bigint REFERENCES orders (id),
  accepted_at          timestamptz,
  expired_at           timestamptz,
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  -- 0023: a pay link (no saved card) or a charge to the saved card.
  kind                 text NOT NULL DEFAULT 'pay_link'
                         CONSTRAINT waitlist_offers_kind_check CHECK (kind IN ('pay_link', 'auto_charge')),
  failure_reason       text,
  -- The seat is held from the moment the offer is queued (even overnight),
  -- so an offered seat never goes back on public sale (rules §6).
  CHECK (trigger = 'second_session' OR seat_hold_id IS NOT NULL),
  CHECK (trigger <> 'manual' OR offered_by_user_id IS NOT NULL)
);
CREATE UNIQUE INDEX waitlist_offers_one_open ON waitlist_offers (waitlist_entry_id)
  WHERE status IN ('queued', 'sent');
CREATE INDEX waitlist_offers_dispatch_idx ON waitlist_offers (send_after) WHERE status = 'queued';
CREATE INDEX waitlist_offers_expiry_idx ON waitlist_offers (expires_at) WHERE status = 'sent';
CREATE INDEX waitlist_offers_entry_idx ON waitlist_offers (waitlist_entry_id);
COMMENT ON TABLE waitlist_offers IS '[OWNED] Each seat offer to a waitlisted student, with its hold and timing.';
COMMENT ON COLUMN waitlist_offers.kind IS 'pay_link: a link to pay within 2 hours (no saved card). auto_charge: the saved card is charged and the seat given at once; declined if the card is refused.';


-- =============================================================================
-- 7. REGISTRATIONS (one per attendee seat = one GHL opportunity)
-- =============================================================================

CREATE TABLE registrations (
  id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id               uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  order_id                bigint NOT NULL REFERENCES orders (id),
  seat_hold_id            bigint REFERENCES seat_holds (id),
  session_id              bigint NOT NULL,                 -- changes on transfer; history in registration_transfers
  product_id              bigint NOT NULL,
  person_id               bigint REFERENCES people (id),   -- linked when confirmed and upserted to GHL
  waitlist_entry_id       bigint REFERENCES waitlist_entries (id),
  -- Attendee details as entered at booking (edited only through the console).
  attendee_first_name     text NOT NULL,
  attendee_last_name      text NOT NULL,
  attendee_email          citext NOT NULL,
  attendee_phone_e164     text CHECK (attendee_phone_e164 ~ '^\+[1-9][0-9]{7,14}$'),
  status                  text NOT NULL DEFAULT 'pending' CHECK (status IN (
                            'pending',          -- in an active hold, not paid
                            'awaiting_payment', -- invoice / PO: seat confirmed, money due
                            'confirmed',        -- paid
                            'displaced',        -- NBC cancelled the class; awaiting transfer or refund
                            'completed',        -- attended, marked Complete
                            'no_show',
                            'cancelled',        -- cancelled (refunded per policy, or not)
                            'forfeited',        -- fee lost: under-24-hour notice, late arrival, weather no-show
                            'expired')),        -- hold lapsed unpaid
  cancel_reason_code      text CHECK (cancel_reason_code IN (
                            'customer_request', 'late_notice', 'late_arrival', 'nbc_low_enrollment',
                            'nbc_weather', 'nbc_other', 'duplicate', 'admin',
                            'credit')),                -- 0024: turned into a credit code
  rebooked_from_registration_id bigint REFERENCES registrations (id),  -- 50%-off re-registration after a forfeit
  unit_price_cents        integer NOT NULL CHECK (unit_price_cents >= 0),
  discount_cents          integer NOT NULL DEFAULT 0 CHECK (discount_cents >= 0),
  amount_paid_cents       integer NOT NULL DEFAULT 0 CHECK (amount_paid_cents >= 0),
  amount_refunded_cents   integer NOT NULL DEFAULT 0 CHECK (amount_refunded_cents >= 0),
  reg_type                text CHECK (reg_type IN ('new', 'existing')),   -- GHL "Reg Type"
  prerequisites_done_at   timestamptz,                     -- Instructor Training prerequisites received
  checked_in_at           timestamptz,
  ghl_opportunity_id      text UNIQUE,
  ghl_stage_pushed        text,                            -- last stage the engine wrote (drift detection)
  ghl_synced_at           timestamptz,
  confirmed_at            timestamptz,
  cancelled_at            timestamptz,
  cancel_reason           text,
  completed_at            timestamptz,
  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now(),
  -- A friend's seat ("Bring a friend"), priced, tagged and counted as such (0008).
  is_bring_a_friend       boolean NOT NULL DEFAULT false,
  -- The student's Red Cross certificate link, recorded by the Ops Hub (0024).
  certificate_url         text CHECK (certificate_url ~ '^https://'),
  certificate_recorded_at timestamptz,
  -- The student's birth date, when asked at registration (0026; under-18 shows on the roster).
  attendee_birth_date     date
    CHECK (attendee_birth_date IS NULL OR attendee_birth_date BETWEEN DATE '1900-01-01' AND DATE '2100-01-01'),
  -- 0033: a seat in a virtual class: the kit was bought with it, or the student has their own.
  virtual_kit             text CHECK (virtual_kit IN ('bought', 'own')),
  -- 0044: the note an instructor picked on the roster; held from certificate processing until resolved.
  roster_note                     text,
  roster_note_detail              text,
  roster_note_at                  timestamptz,
  roster_note_by_user_id          bigint REFERENCES user_accounts (id),
  roster_note_resolved_at         timestamptz,
  roster_note_resolved_by_user_id bigint REFERENCES user_accounts (id),
  CONSTRAINT registrations_roster_note_shape CHECK (
    (roster_note IS NULL OR length(trim(roster_note)) BETWEEN 1 AND 200)
    AND (roster_note_detail IS NULL OR (roster_note IS NOT NULL AND length(roster_note_detail) <= 1000))
    AND ((roster_note IS NULL) = (roster_note_at IS NULL))
    AND ((roster_note_resolved_at IS NULL) = (roster_note_resolved_by_user_id IS NULL))
    AND (roster_note_resolved_at IS NULL OR roster_note IS NOT NULL)),
  FOREIGN KEY (session_id, product_id) REFERENCES session_products (session_id, product_id),
  -- Each named attendee needs their own email, or GHL would merge them into one contact.
  UNIQUE (order_id, attendee_email),
  CHECK (amount_refunded_cents <= amount_paid_cents),
  CHECK (discount_cents <= unit_price_cents),
  CHECK (status <> 'pending' OR seat_hold_id IS NOT NULL),
  CHECK (status NOT IN ('confirmed', 'completed', 'no_show') OR confirmed_at IS NOT NULL),
  CHECK (status NOT IN ('cancelled', 'forfeited') OR (cancelled_at IS NOT NULL AND cancel_reason_code IS NOT NULL)),
  CHECK (rebooked_from_registration_id IS NULL OR rebooked_from_registration_id <> id)
);
CREATE INDEX registrations_session_idx ON registrations (session_id, status);
CREATE INDEX registrations_order_idx ON registrations (order_id);
CREATE INDEX registrations_roster_note_held_idx ON registrations (session_id)
  WHERE roster_note IS NOT NULL AND roster_note_resolved_at IS NULL;
COMMENT ON COLUMN registrations.roster_note IS 'The note an instructor picked on the roster (from app_settings roster_note_options); held from certificate processing until roster_note_resolved_at (0044).';
CREATE INDEX registrations_person_idx ON registrations (person_id);
CREATE INDEX registrations_hold_idx ON registrations (seat_hold_id);
CREATE INDEX registrations_email_idx ON registrations (attendee_email);
CREATE INDEX registrations_phone_idx ON registrations (attendee_phone_e164);
CREATE INDEX registrations_name_trgm ON registrations
  USING gin ((attendee_first_name || ' ' || attendee_last_name) gin_trgm_ops);
-- The same person cannot hold two live seats in one class.
CREATE UNIQUE INDEX registrations_one_seat_per_person ON registrations (session_id, person_id)
  WHERE person_id IS NOT NULL AND status IN ('awaiting_payment', 'confirmed', 'completed', 'no_show');
COMMENT ON TABLE registrations IS '[OWNED + REF ghl_opportunity_id] One seat for one named attendee: the enrollment. Maps 1:1 to a GHL opportunity whose stage the engine drives. attendee_* is the name on the certificate and the details as booked (engine-owned, edited only in the console); live contact details are read through person_id → people (GHL mirror). Seat-consuming statuses: awaiting_payment, confirmed, completed, no_show (pending seats count via their hold). Transfers used per policy are counted from registration_transfers.';

CREATE TABLE registration_transfers (
  id                       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  registration_id          bigint NOT NULL REFERENCES registrations (id),
  from_session_id          bigint NOT NULL REFERENCES sessions (id),
  from_product_id          bigint NOT NULL REFERENCES products (id),
  to_session_id            bigint NOT NULL REFERENCES sessions (id),
  to_product_id            bigint NOT NULL REFERENCES products (id),
  reason                   text NOT NULL CHECK (reason IN (
                             'customer_request', 'class_cancelled', 'class_rescheduled', 'admin_correction')),
  via                      text NOT NULL CHECK (via IN ('console', 'bulk', 'customer_link')),
  bulk_batch_id            uuid,                       -- groups a cancelled class's bulk transfer
  price_difference_cents   integer NOT NULL DEFAULT 0, -- + charged to customer, − credited
  fee_cents                integer NOT NULL DEFAULT 0 CHECK (fee_cents >= 0),
  policy_rule              text,                       -- which rule applied, e.g. 'IT_7_13_DAYS_FEE'
  policy_version_id        bigint REFERENCES policy_versions (id),
  settlement_order_id      bigint REFERENCES orders (id),   -- extra charge
  performed_by_user_id    bigint REFERENCES user_accounts (id),
  created_at               timestamptz NOT NULL DEFAULT now(),
  CHECK (from_session_id <> to_session_id OR from_product_id <> to_product_id),
  CHECK (via = 'customer_link' OR performed_by_user_id IS NOT NULL)
);
CREATE INDEX registration_transfers_reg_idx ON registration_transfers (registration_id);
CREATE INDEX registration_transfers_from_idx ON registration_transfers (from_session_id);
CREATE INDEX registration_transfers_to_idx ON registration_transfers (to_session_id);
COMMENT ON TABLE registration_transfers IS '[OWNED] Every move of a registration between classes, with the price difference, fee and rule used. The registration keeps its GHL opportunity across transfers.';


-- =============================================================================
-- 8. MONEY: PAYMENTS AND REFUNDS
-- =============================================================================

CREATE TABLE payments (
  id                        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  order_id                  bigint NOT NULL REFERENCES orders (id),
  method                    text NOT NULL CHECK (method IN ('card', 'invoice', 'manual')),
  status                    text NOT NULL CHECK (status IN ('succeeded', 'pending', 'failed', 'disputed')),
  amount_cents              integer NOT NULL CHECK (amount_cents > 0),
  currency                  char(3) NOT NULL DEFAULT 'USD',
  stripe_payment_intent_id  text UNIQUE,   -- 'pi_...'
  stripe_charge_id          text UNIQUE,   -- 'ch_...'
  stripe_invoice_id         text,
  received_at               timestamptz,
  disputed_at               timestamptz,
  manual_reference          text,          -- cheque no. etc. for 'manual'
  recorded_by_user_id      bigint REFERENCES user_accounts (id),
  livemode                  boolean NOT NULL,
  created_at                timestamptz NOT NULL DEFAULT now(),
  updated_at                timestamptz NOT NULL DEFAULT now(),
  CHECK (method <> 'manual' OR recorded_by_user_id IS NOT NULL)
);
CREATE INDEX payments_order_idx ON payments (order_id);
CREATE INDEX payments_invoice_idx ON payments (stripe_invoice_id);
COMMENT ON TABLE payments IS '[REF: Stripe + OWNED amounts] Money received against an order. Card data never reaches the engine.';

CREATE TABLE refunds (
  id                         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  order_id                   bigint NOT NULL REFERENCES orders (id),
  payment_id                 bigint REFERENCES payments (id),
  registration_id            bigint REFERENCES registrations (id),
  transfer_id                bigint REFERENCES registration_transfers (id),
  amount_cents               integer NOT NULL CHECK (amount_cents > 0),
  reason                     text NOT NULL CHECK (reason IN (
                               'customer_cancel', 'class_cancelled', 'transfer_credit',
                               'late_payment_no_seat', 'duplicate', 'goodwill', 'other')),
  source                     text NOT NULL DEFAULT 'console'
                               CHECK (source IN ('console', 'engine_auto', 'stripe_dashboard')),
  policy_rule                text,
  policy_version_id          bigint REFERENCES policy_versions (id),
  status                     text NOT NULL DEFAULT 'requested' CHECK (status IN (
                               'requested', 'approved', 'processing', 'succeeded', 'failed', 'rejected')),
  requires_manager_approval  boolean NOT NULL DEFAULT false,
  requested_by_user_id      bigint REFERENCES user_accounts (id),
  approved_by_user_id       bigint REFERENCES user_accounts (id),
  approved_at                timestamptz,
  stripe_refund_id           text UNIQUE,   -- 're_...'
  processed_at               timestamptz,
  failure_reason             text,
  note                       text,
  created_at                 timestamptz NOT NULL DEFAULT now(),
  updated_at                 timestamptz NOT NULL DEFAULT now(),
  CHECK (NOT requires_manager_approval
         OR status IN ('requested', 'rejected')
         OR approved_by_user_id IS NOT NULL),
  CHECK (source <> 'console' OR requested_by_user_id IS NOT NULL)
);
CREATE INDEX refunds_order_idx ON refunds (order_id);
CREATE INDEX refunds_registration_idx ON refunds (registration_id);
CREATE INDEX refunds_pending_approval_idx ON refunds (created_at)
  WHERE status = 'requested' AND requires_manager_approval;
COMMENT ON TABLE refunds IS '[OWNED + REF stripe_refund_id] Every refund, whether from the console, automatic (late payment, no seat), or done directly in the Stripe Dashboard (caught by webhook).';

ALTER TABLE registration_transfers
  ADD COLUMN settlement_refund_id bigint REFERENCES refunds (id);


-- =============================================================================
-- 8b. BOOKING QUESTIONS AND ADD-ONS (set up by staff; 0008)
-- =============================================================================

-- Questions the booking page asks. Staff add and edit them on the Booking
-- questions page, so a new question is a data change, not a release.
CREATE TABLE booking_questions (
  id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  label                text NOT NULL CHECK (length(trim(label)) > 0),
  help_text            text,
  kind                 text NOT NULL CHECK (kind IN ('short_text', 'long_text', 'yes_no', 'choice')),
  choices              text[] NOT NULL DEFAULT '{}',
  is_required          boolean NOT NULL DEFAULT false,
  asked_for            text NOT NULL DEFAULT 'attendee' CHECK (asked_for IN ('attendee', 'booking')),
  delivery_mode        text CHECK (delivery_mode IN ('blended', 'classroom', 'virtual')),
  ghl_field_key        text CHECK (ghl_field_key ~ '^opportunity\.[a-z0-9_]+$'),
  is_active            boolean NOT NULL DEFAULT true,
  sort_order           integer NOT NULL DEFAULT 0,
  created_by_user_id   bigint REFERENCES user_accounts (id),
  updated_by_user_id   bigint REFERENCES user_accounts (id),
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  follow_up            text CONSTRAINT booking_questions_follow_up CHECK (follow_up IS NULL OR (follow_up = 'contact' AND kind = 'yes_no')),
  CONSTRAINT booking_questions_choices_check CHECK (kind <> 'choice' OR cardinality(choices) >= 2)
);
COMMENT ON COLUMN booking_questions.follow_up IS 'contact: a Yes asks for a person''s name and email (0041, the certificate copy question).';
COMMENT ON TABLE booking_questions IS '[OWNED] Questions the booking page asks, per attendee or once per booking. Edited by staff on the Booking questions page; no course rows = every course.';

CREATE TABLE booking_question_courses (
  question_id       bigint NOT NULL REFERENCES booking_questions (id) ON DELETE CASCADE,
  course_family_id  smallint NOT NULL REFERENCES course_families (id),
  PRIMARY KEY (question_id, course_family_id)
);
COMMENT ON TABLE booking_question_courses IS '[OWNED] Courses a booking question is asked for (none = every course).';

CREATE TABLE booking_answers (
  id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  order_id         bigint NOT NULL REFERENCES orders (id),
  registration_id  bigint REFERENCES registrations (id),
  question_id      bigint NOT NULL REFERENCES booking_questions (id),
  question_label   text NOT NULL,
  answer           text NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT booking_answers_one_per_question UNIQUE NULLS NOT DISTINCT (order_id, registration_id, question_id)
);
CREATE INDEX booking_answers_registration_idx ON booking_answers (registration_id);
COMMENT ON TABLE booking_answers IS '[SNAPSHOT] Answers given at booking, with the question as it was worded then. registration_id is empty for once-per-booking questions.';

-- Extras sold on the booking page (wallet card, kit, ...). Staff create
-- them and choose which ones booking pages show.
CREATE TABLE addons (
  id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  code                  text NOT NULL UNIQUE CHECK (code ~ '^[a-z0-9]+(-[a-z0-9]+)*$'),
  name                  text NOT NULL CHECK (length(trim(name)) > 0),
  description           text,
  price_cents           integer NOT NULL CHECK (price_cents >= 0),
  per                   text NOT NULL DEFAULT 'seat' CHECK (per IN ('seat', 'booking')),
  show_on_booking_page  boolean NOT NULL DEFAULT false,
  sort_order            integer NOT NULL DEFAULT 0,
  created_by_user_id    bigint REFERENCES user_accounts (id),
  updated_by_user_id    bigint REFERENCES user_accounts (id),
  created_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now(),
  ships                 boolean NOT NULL DEFAULT false,  -- 0014: posted to the customer (asks for an address)
  -- 0033: the add-on comes with a seat in a virtual class of this course (BLS + Virtual First Aid)
  books_virtual_course  text CHECK (books_virtual_course IN ('A&P', 'Adult', 'First Aid'))
);
COMMENT ON TABLE addons IS '[OWNED] Extras sold with a seat or a booking (wallet card, kit, ...). Staff create them and choose whether booking pages show them; no course rows = every course.';

CREATE TABLE addon_courses (
  addon_id          bigint NOT NULL REFERENCES addons (id) ON DELETE CASCADE,
  course_family_id  smallint NOT NULL REFERENCES course_families (id),
  delivery_mode     text CONSTRAINT addon_courses_delivery_mode_check
                      CHECK (delivery_mode IN ('blended', 'classroom', 'virtual')),   -- 0030: NULL = every format
  PRIMARY KEY (addon_id, course_family_id)
);
COMMENT ON TABLE addon_courses IS '[OWNED] Courses an add-on is offered with (none = every course).';
COMMENT ON COLUMN addon_courses.delivery_mode IS
  'Only classes of this format (blended or classroom); NULL = both. Course + format = an Enrollware course type.';

CREATE TABLE order_addons (
  id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  order_id           bigint NOT NULL REFERENCES orders (id),
  addon_id           bigint NOT NULL REFERENCES addons (id),
  registration_id    bigint REFERENCES registrations (id),
  name               text NOT NULL,
  unit_price_cents   integer NOT NULL CHECK (unit_price_cents >= 0),
  quantity           integer NOT NULL DEFAULT 1 CHECK (quantity > 0),
  discount_cents     integer NOT NULL DEFAULT 0 CHECK (discount_cents >= 0),
  amount_paid_cents  integer NOT NULL DEFAULT 0 CHECK (amount_paid_cents >= 0),
  status             text NOT NULL DEFAULT 'pending'
                       CHECK (status IN ('pending', 'paid', 'expired', 'cancelled', 'refunded')),
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT order_addons_one_per_seat UNIQUE NULLS NOT DISTINCT (order_id, addon_id, registration_id),
  CONSTRAINT order_addons_discount_check CHECK (discount_cents <= unit_price_cents * quantity),
  -- 0033: the virtual class picked with an add-on that books one, and the seat made there once paid
  session_id         bigint REFERENCES sessions (id),
  registration_made_id bigint REFERENCES registrations (id)
);

-- 0014: where a shipped add-on goes, and whether it went (replaces Enrollware's Delivery / Date Shipped / Tracking #)
CREATE TABLE addon_shipments (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  order_addon_id      bigint NOT NULL UNIQUE REFERENCES order_addons (id),
  ship_to_name        text NOT NULL CHECK (length(trim(ship_to_name)) > 0),
  address_line1       text NOT NULL CHECK (length(trim(address_line1)) > 0),
  address_line2       text,
  city                text NOT NULL CHECK (length(trim(city)) > 0),
  state_code          text NOT NULL CHECK (state_code ~ '^[A-Z]{2}$'),
  postal_code         text NOT NULL CHECK (postal_code ~ '^[0-9]{5}(-[0-9]{4})?$'),
  status              text NOT NULL DEFAULT 'to_ship' CHECK (status IN ('to_ship', 'shipped', 'delivered', 'cancelled')),
  carrier             text,
  tracking_number     text,
  shipped_on          date,
  shipped_by_user_id  bigint REFERENCES user_accounts (id),
  note                text,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT addon_shipments_shipped_complete CHECK (status NOT IN ('shipped', 'delivered') OR shipped_on IS NOT NULL)
);
CREATE INDEX addon_shipments_status_idx ON addon_shipments (status, created_at);
COMMENT ON TABLE addon_shipments IS '[OWNED] Where a shipped add-on (kit, supplies) goes, and whether it went (replaces Enrollware''s Delivery / Date Shipped / Tracking # fields).';

-- 0014: card disputes (chargebacks) as Stripe reports them
CREATE TABLE payment_disputes (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  stripe_dispute_id   text NOT NULL UNIQUE,          -- 'dp_...'
  payment_id          bigint REFERENCES payments (id),
  order_id            bigint REFERENCES orders (id),
  stripe_charge_id    text,
  amount_cents        integer NOT NULL CHECK (amount_cents >= 0),
  reason              text,                          -- Stripe's: fraudulent, product_not_received, ...
  status              text NOT NULL,                 -- Stripe's: needs_response, under_review, won, lost, ...
  evidence_due_by     timestamptz,
  opened_at           timestamptz NOT NULL DEFAULT now(),
  closed_at           timestamptz,
  livemode            boolean NOT NULL,
  raw                 jsonb NOT NULL,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX payment_disputes_order_idx ON payment_disputes (order_id);
COMMENT ON TABLE payment_disputes IS '[MIRROR of Stripe] Card disputes (chargebacks) as Stripe reports them; the evidence is sent in Stripe.';
COMMENT ON COLUMN sessions.red_cross_class_numbers IS 'The Red Cross Learning Center class number(s) (CLS) of this class, from the Red Cross class list (the Ops Hub sends them) or typed by staff.';
COMMENT ON COLUMN addons.ships IS 'A physical item NBC posts (a kit, supplies): the booking page asks where to send it.';
COMMENT ON COLUMN orders.saved_payment_method_id IS 'Stripe''s id for the card the buyer agreed to save at checkout (the card itself stays at Stripe).';
CREATE INDEX order_addons_registration_idx ON order_addons (registration_id);
COMMENT ON TABLE order_addons IS '[SNAPSHOT + OWNED status] Add-ons bought in an order, with the name and price as sold. registration_id is the seat for per-seat add-ons.';


-- =============================================================================
-- 9. INSTRUCTORS (portal: Jan 11 – Feb 5 build)
-- =============================================================================

CREATE TABLE instructors (
  id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id             uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  first_name            text NOT NULL,
  last_name             text NOT NULL,
  user_account_id       bigint UNIQUE REFERENCES user_accounts (id),  -- set when invited to the portal
  email                 citext UNIQUE,                  -- contact address (sign-in lives on the account); may be missing in Airtable
  phone_e164            text CHECK (phone_e164 ~ '^\+[1-9][0-9]{7,14}$'),
  status                text NOT NULL DEFAULT 'active'
                          CHECK (status IN ('onboarding', 'active', 'inactive', 'suspended', 'lead')),
  home_metro_id         bigint REFERENCES metros (id),
  hub_metro_id          bigint REFERENCES metros (id),  -- member of a HUB (first right of refusal)
  hub_priority          text CHECK (hub_priority IN ('primary', 'secondary')),
  performance_tier      smallint CHECK (performance_tier BETWEEN 1 AND 5),  -- 1 = top
  reliability_score     numeric(5,2) CHECK (reliability_score BETWEEN 0 AND 100),
  home_latitude         numeric(9,6),
  home_longitude        numeric(9,6),
  travel_radius_miles   integer CHECK (travel_radius_miles > 0),
  airtable_record_id    text UNIQUE REFERENCES airtable_records (record_id),
  qbo_vendor_id         text,                           -- QuickBooks Online vendor reference
  created_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now(),
  -- 0011: Airtable's Instructors fields, as typed there.
  full_name                 text,                       -- Name
  hub_key                   text,
  city                      text,
  state                     text,
  postal_code               text,
  active_in_enrollware      boolean,
  is_hub_instructor         boolean NOT NULL DEFAULT false,
  interested_in_leading_hub boolean NOT NULL DEFAULT false,
  additional_certs          text,
  certs_last_synced_on      date,
  available_days            text[] NOT NULL DEFAULT '{}',   -- Mon .. Sun
  available_times           text[] NOT NULL DEFAULT '{}',   -- Morning, Afternoon, Evening
  classes_per_month         integer CHECK (classes_per_month >= 0),
  locations_to_avoid        text,
  notice_needed             text,                       -- Same week / 1 week / 2+ weeks
  availability_notes        text,
  availability_updated_on   date,
  availability_updated_by   text,
  outreach_status           text,
  last_contact_on           date,
  next_follow_up_on         date,
  outreach_notes            text,
  removal_recommended_on    date,
  removal_reason            text,
  removal_status            text,                       -- Recommended / Approved / Removed / Kept
  remove_from               text[] NOT NULL DEFAULT '{}',
  associate                 boolean,
  page_type                 text,                       -- Pre-Approval / HUB Lead / HUB Team Member / Open Bidding
  date_approval_url         text,
  other_enrollware_accounts text,                       -- matches Enrollware history to the instructor
  source_synced_at          timestamptz,
  source_deleted_at         timestamptz,
  -- 0020: the rest of Airtable's live Instructors table (read only; Airtable stays the source).
  airtable_status           text,                       -- STATUS as typed: Lead / Working / Active / Inactive / DoNotContact
  do_not_contact            boolean NOT NULL DEFAULT false,   -- STATUS DoNotContact or Contact Status "Do not contact"
  employment_types          text[] NOT NULL DEFAULT '{}',     -- Employment Type: 1099 / Associate / Paid Coaching Program
  rclc_name                 text,                       -- RCLC Name (Red Cross Learning Center)
  rclc_email                citext,                     -- RCLC Email
  business_name             text,
  qb_registered_business_name text,
  quickbooks_vendor         text,                       -- QuickBooks Vendor (the vendor's name in QuickBooks)
  quickbooks_prefix         text,
  address_line1             text,
  address_line2             text,
  additional_emails         text,                       -- Additional Email(s), as typed
  additional_phone          text,
  website_url               text,
  lead_source               text,
  lead_source_detail        text,
  referral                  text,
  date_added_on             date,
  sms_opt_out               boolean NOT NULL DEFAULT false,
  email_opt_out             boolean NOT NULL DEFAULT false,
  curriculums               text[] NOT NULL DEFAULT '{}',     -- AHA / ARC / ASHI / HSI / Other
  certifications            text[] NOT NULL DEFAULT '{}',     -- Certifications (course names, e.g. BLS, ACLS, BOOST: FAST)
  aha_2025_update_complete  boolean,
  aha_with_nbc              boolean,
  aha_tc_alignment_validated boolean,
  additional_arc_alignments text,
  certs_per_year            integer CHECK (certs_per_year >= 0),    -- Certs Per Year (Processed)
  equipment_aed_trainers    integer CHECK (equipment_aed_trainers >= 0),
  equipment_adult_manikins  integer CHECK (equipment_adult_manikins >= 0),
  equipment_adult_bvms      integer CHECK (equipment_adult_bvms >= 0),
  equipment_pediatric_manikins integer CHECK (equipment_pediatric_manikins >= 0),
  equipment_pediatric_bvms  integer CHECK (equipment_pediatric_bvms >= 0),
  equipment_limb_trainers   integer CHECK (equipment_limb_trainers >= 0),
  has_av_equipment          boolean,                    -- A/V Equipment
  additional_equipment      text,
  has_liability_insurance   boolean,                    -- General Liability Insurance
  onboarding_status         text[] NOT NULL DEFAULT '{}',
  onboarding_on             date,
  onboarding_approved_on    date,
  associate_call_on         date,                       -- Associate Partner Call Date (Completed)
  handbook_signed_on        date,                       -- Instructor Handbook Signed
  onboarding_checks         text[] NOT NULL DEFAULT '{}',     -- the onboarding checkboxes ticked (their names)
  enrollware_username       text,
  max_travel_hours          text,
  weekly_hours              jsonb,                      -- {"Mon": ["8:00 AM", "5:00 PM"], "Tue": "NOT AVAILABLE", ...}
  location_orphan           boolean NOT NULL DEFAULT false,
  desired_monthly_income    text,
  contact_status_reason     text,
  onboarding_goals          text,
  teaching_experience       text,
  additional_notes          text,
  CHECK ((hub_metro_id IS NULL) = (hub_priority IS NULL))
);
COMMENT ON TABLE instructors IS '[MIRROR: Airtable Instructors] Teaching profile: contact, city areas, certifications, availability, outreach and removal, onboarding, equipment and QuickBooks details, as Airtable has them (status lead = a recruiting lead, not yet an instructor). Linked to a user account (role "instructor") only when an admin gives an account the instructor role. Lead vs helper is per class, in assignments.role.';
CREATE INDEX instructors_status_idx ON instructors (status) WHERE source_deleted_at IS NULL;

CREATE TABLE instructor_certs (
  id                     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  instructor_id          bigint NOT NULL REFERENCES instructors (id) ON DELETE CASCADE,
  cert_type              text NOT NULL,                 -- e.g. 'ARC_BLS_INSTRUCTOR'
  cert_number            text,
  issued_on              date,
  expires_on             date NOT NULL,
  verified_by_user_id   bigint REFERENCES user_accounts (id),
  verified_at            timestamptz,
  created_at             timestamptz NOT NULL DEFAULT now(),
  updated_at             timestamptz NOT NULL DEFAULT now(),
  CHECK (issued_on IS NULL OR expires_on > issued_on)
);
CREATE INDEX instructor_certs_lookup_idx ON instructor_certs (instructor_id, cert_type, expires_on);
COMMENT ON TABLE instructor_certs IS '[OWNED] ARC certifications. A lead or co-instructor needs one valid on the class date; so does a certified helper (any type in the certified_helper_cert_types setting).';

-- Which certification qualifies someone to teach which course family.
CREATE TABLE cert_type_course_families (
  cert_type         text NOT NULL,
  course_family_id  smallint NOT NULL REFERENCES course_families (id),
  PRIMARY KEY (cert_type, course_family_id)
);
COMMENT ON TABLE cert_type_course_families IS '[OWNED] Eligibility map: cert type → course families.';

CREATE TABLE instructor_equipment (
  instructor_id     bigint NOT NULL REFERENCES instructors (id) ON DELETE CASCADE,
  course_family_id  smallint NOT NULL REFERENCES course_families (id),
  verified_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (instructor_id, course_family_id)
);
COMMENT ON TABLE instructor_equipment IS '[OWNED] "Has the equipment" eligibility check, per course family.';

CREATE TABLE availability_blocks (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  instructor_id   bigint NOT NULL REFERENCES instructors (id) ON DELETE CASCADE,
  during          tstzrange NOT NULL CHECK (NOT isempty(during)),
  note            text,
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX availability_blocks_idx ON availability_blocks USING gist (instructor_id, during);
COMMENT ON TABLE availability_blocks IS '[OWNED] Times an instructor says they can teach (recurring patterns are expanded into rows by the portal).';

CREATE TABLE time_off (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  instructor_id   bigint NOT NULL REFERENCES instructors (id) ON DELETE CASCADE,
  during          tstzrange NOT NULL CHECK (NOT isempty(during)),
  reason          text,
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX time_off_idx ON time_off USING gist (instructor_id, during);
COMMENT ON TABLE time_off IS '[OWNED] Blocks an instructor from offers.';

CREATE TABLE rate_card (
  id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  course_family_id  smallint NOT NULL REFERENCES course_families (id),
  role              text NOT NULL CHECK (role IN ('lead', 'co')),
  rate_cents        integer NOT NULL CHECK (rate_cents >= 0),
  effective         daterange NOT NULL CHECK (NOT isempty(effective)),
  created_at        timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT rate_card_no_overlap
    EXCLUDE USING gist (course_family_id WITH =, role WITH =, effective WITH &&)
);
COMMENT ON TABLE rate_card IS '[OWNED] Set pay per class by course family and role. No rate bidding.';

-- 0011: instructor data from Airtable (read only).
-- The city areas an instructor covers ("Virginia - Richmond"), with the engine's
-- city area when it has one by that name.
CREATE TABLE instructor_metros (
  instructor_id  bigint NOT NULL REFERENCES instructors (id) ON DELETE CASCADE,
  metro_label    text NOT NULL,
  metro_id       bigint REFERENCES metros (id),
  PRIMARY KEY (instructor_id, metro_label)
);
COMMENT ON TABLE instructor_metros IS '[MIRROR: Airtable Instructors.Metros] The city areas each instructor covers.';

-- HUB teams: who leads whom (Airtable's HUB Lead / HUB Team Members).
CREATE TABLE instructor_hub_members (
  lead_instructor_id    bigint NOT NULL REFERENCES instructors (id) ON DELETE CASCADE,
  member_instructor_id  bigint NOT NULL REFERENCES instructors (id) ON DELETE CASCADE,
  PRIMARY KEY (lead_instructor_id, member_instructor_id),
  CHECK (lead_instructor_id <> member_instructor_id)
);
COMMENT ON TABLE instructor_hub_members IS '[MIRROR: Airtable Instructors.HUB Lead / HUB Team Members] HUB team membership.';

-- Locations an instructor is pre-approved for, has taught at, or taught at
-- before the location went inactive. Keyed by the Master Locations record, so
-- locations with no class on sale (no site here) are kept too.
CREATE TABLE instructor_locations (
  instructor_id       bigint NOT NULL REFERENCES instructors (id) ON DELETE CASCADE,
  location_record_id  text NOT NULL,
  relation            text NOT NULL CHECK (relation IN ('pre_approved', 'taught', 'taught_inactive')),
  site_id             bigint REFERENCES sites (id),
  PRIMARY KEY (instructor_id, location_record_id, relation)
);
CREATE INDEX instructor_locations_site_idx ON instructor_locations (site_id, relation);
COMMENT ON TABLE instructor_locations IS '[MIRROR: Airtable Instructors.Locations - Pre-Approval / Taught At] Instructor-location relations.';

-- How each location is staffed (Master Locations' instructor fields). Staff
-- only: it holds pay and private notes, so it is kept apart from sites, which
-- public pages read.
CREATE TABLE location_instructor_settings (
  location_record_id             text PRIMARY KEY,
  site_id                        bigint UNIQUE REFERENCES sites (id),
  location_name                  text,
  assignment_types               text[] NOT NULL DEFAULT '{}',
  primary_instructor_name        text,
  primary_instructor_id          bigint REFERENCES instructors (id),
  hub_primary_instructor_name    text,
  hub_primary_instructor_id      bigint REFERENCES instructors (id),
  hub_secondary_instructor_name  text,
  hub_secondary_instructor_id    bigint REFERENCES instructors (id),
  is_instructor_training_location boolean,
  instructor_notes               text,
  extra_pay_cents                integer CHECK (extra_pay_cents >= 0),
  extra_pay_reason               text,
  updated_at                     timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE location_instructor_settings IS '[MIRROR: Airtable Master Locations] Instructor assignment type, primary and HUB instructors, instructor notes and extra pay per location. Staff only; never on public pages.';

-- Per class: the lead named in Airtable matched to an instructor, and the
-- class's instructor planning fields.
CREATE TABLE session_instructor_details (
  session_id           bigint PRIMARY KEY REFERENCES sessions (id) ON DELETE CASCADE,
  lead_instructor_id   bigint REFERENCES instructors (id),
  instructor_assigned  boolean NOT NULL DEFAULT false,
  availability_status  text,
  performance_tier     text,
  updated_at           timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX session_instructor_details_lead_idx ON session_instructor_details (lead_instructor_id);
COMMENT ON TABLE session_instructor_details IS '[MIRROR: Airtable Class Schedule] ASSIGN INSTRUCTOR matched to an instructor, Instructor Assigned, availability status and performance tier.';

-- Instructor Recruiting Needs: locations that need an instructor, and why.
CREATE TABLE recruiting_needs (
  id                                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  airtable_record_id                text NOT NULL UNIQUE REFERENCES airtable_records (record_id),
  need                              text,
  location_record_ids               text[] NOT NULL DEFAULT '{}',
  need_reasons                      text[] NOT NULL DEFAULT '{}',
  recruiting_status                 text,
  recruiting_notes                  text,
  enrollware_no_instructor_cancels  integer,
  cls_lost_cents                    bigint,
  profit_while_running_cents        bigint,
  students_per_class                numeric(8,1),
  last_month_held                   text,
  airtable_created_at               timestamptz,
  source_synced_at                  timestamptz,
  source_deleted_at                 timestamptz
);
COMMENT ON TABLE recruiting_needs IS '[MIRROR: Airtable Instructor Recruiting Needs] Locations that need an instructor, with the no-instructor cancellations behind each.';

CREATE TABLE recruiting_need_classes (
  recruiting_need_id  bigint NOT NULL REFERENCES recruiting_needs (id) ON DELETE CASCADE,
  class_record_id     text NOT NULL,
  session_id          bigint REFERENCES sessions (id),
  PRIMARY KEY (recruiting_need_id, class_record_id)
);
COMMENT ON TABLE recruiting_need_classes IS '[MIRROR: Airtable Instructor Recruiting Needs.No-Instructor Cancelled Classes] The cancelled classes behind a need.';

-- Airtable's Cert Status, worked out from the r.25 certifications.
CREATE VIEW instructor_cert_status AS
SELECT i.id AS instructor_id,
       CASE WHEN NOT EXISTS (SELECT 1 FROM instructor_certs c WHERE c.instructor_id = i.id
                               AND c.cert_type LIKE '%\_R25' ESCAPE '\') THEN 'No r.25'
            WHEN EXISTS (SELECT 1 FROM instructor_certs c WHERE c.instructor_id = i.id
                           AND c.cert_type LIKE '%\_R25' ESCAPE '\' AND c.expires_on < current_date) THEN 'Expired'
            WHEN EXISTS (SELECT 1 FROM instructor_certs c WHERE c.instructor_id = i.id
                           AND c.cert_type LIKE '%\_R25' ESCAPE '\' AND c.expires_on < current_date + 60)
              THEN 'Expiring within 60 days'
            ELSE 'Current' END AS cert_status,
       (SELECT min(c.expires_on) FROM instructor_certs c WHERE c.instructor_id = i.id
           AND c.expires_on >= current_date) AS next_expiry
  FROM instructors i;

CREATE TABLE class_offers (
  id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  session_id            bigint NOT NULL REFERENCES sessions (id),
  role                  text NOT NULL CHECK (role IN ('lead', 'co')),
  rate_cents            integer NOT NULL CHECK (rate_cents >= 0),
  priority_until        timestamptz,             -- end of the HUB first-right week (null = open board now)
  status                text NOT NULL DEFAULT 'open'
                          CONSTRAINT class_offers_status_check CHECK (status IN ('open', 'chosen', 'awarded', 'cancelled')),
  opened_at             timestamptz NOT NULL DEFAULT now(),
  closed_at             timestamptz,
  created_by_user_id   bigint REFERENCES user_accounts (id),
  created_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now(),
  -- 0013: instructor bids. 'chosen' = NBC picked a request; a lead waits for Airtable's ASSIGN INSTRUCTOR.
  chosen_request_id     bigint,                  -- FK added after class_offer_requests
  chosen_by_user_id     bigint REFERENCES user_accounts (id),
  chosen_at             timestamptz,
  closed_reason         text,
  CONSTRAINT class_offers_chosen_complete
    CHECK (status <> 'chosen' OR (chosen_request_id IS NOT NULL AND chosen_by_user_id IS NOT NULL AND chosen_at IS NOT NULL)),
  CONSTRAINT class_offers_closed_complete CHECK (status IN ('open', 'chosen') OR closed_at IS NOT NULL)
);
CREATE UNIQUE INDEX class_offers_one_open ON class_offers (session_id, role) WHERE status IN ('open', 'chosen');
CREATE INDEX class_offers_status_idx ON class_offers (status, opened_at);
COMMENT ON TABLE class_offers IS '[OWNED] A teaching slot posted for requests (HUB priority window, then open board).';
COMMENT ON COLUMN class_offers.status IS 'open: instructors may request it; chosen: NBC picked a request (a lead waits for Airtable''s ASSIGN INSTRUCTOR); awarded: the picked instructor is assigned; cancelled: closed without a pick from this offer (closed_reason says why).';

CREATE TABLE class_offer_requests (
  id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  class_offer_id   bigint NOT NULL REFERENCES class_offers (id),
  instructor_id    bigint NOT NULL REFERENCES instructors (id),
  status           text NOT NULL DEFAULT 'pending'
                     CONSTRAINT class_offer_requests_status_check
                     CHECK (status IN ('pending', 'chosen', 'awarded', 'declined', 'withdrawn', 'closed')),
  rank_score       numeric(8,3),             -- tier, distance, fair share of hours, reliability
  rank_inputs      jsonb,                    -- the numbers behind the score, for ops to see
  requested_at     timestamptz NOT NULL DEFAULT now(),
  decided_at       timestamptz,
  awarded_notice_at timestamptz,             -- 0013: the winner's GHL notice was queued
  updated_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (class_offer_id, instructor_id)
);
CREATE INDEX class_offer_requests_instructor_idx ON class_offer_requests (instructor_id, status);
COMMENT ON TABLE class_offer_requests IS '[OWNED] "Request this class" taps, with the ranking ops sees before approving.';
ALTER TABLE class_offers ADD CONSTRAINT class_offers_chosen_request_fkey
  FOREIGN KEY (chosen_request_id) REFERENCES class_offer_requests (id);

-- 0013: open classes already listed in an instructor's daily notice.
CREATE TABLE class_offer_notices (
  class_offer_id  bigint NOT NULL REFERENCES class_offers (id) ON DELETE CASCADE,
  instructor_id   bigint NOT NULL REFERENCES instructors (id) ON DELETE CASCADE,
  noticed_at      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (class_offer_id, instructor_id)
);
COMMENT ON TABLE class_offer_notices IS '[OWNED] Open classes already listed in an instructor''s "new classes for you" notice (sent through GHL).';

CREATE TABLE assignments (
  id                       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  session_id               bigint NOT NULL REFERENCES sessions (id),
  instructor_id            bigint NOT NULL REFERENCES instructors (id),
  role                     text NOT NULL CHECK (role IN ('lead', 'co', 'certified_helper')),  -- 0021: certified helper
  status                   text NOT NULL DEFAULT 'assigned'
                             CHECK (status IN ('assigned', 'released', 'removed', 'completed')),
  source                   text NOT NULL CHECK (source IN ('airtable', 'portal', 'console')),
  class_offer_request_id   bigint UNIQUE REFERENCES class_offer_requests (id),
  rate_cents               integer CHECK (rate_cents >= 0),   -- snapshot from the offer / rate card
  awarded_by_user_id      bigint REFERENCES user_accounts (id),
  awarded_at               timestamptz NOT NULL DEFAULT now(),
  released_at              timestamptz,
  released_by              text CHECK (released_by IN ('instructor', 'ops')),
  release_reason           text,
  session_range            tstzrange NOT NULL,                -- kept equal to the session's time_range
  airtable_written_back_at timestamptz,
  created_at               timestamptz NOT NULL DEFAULT now(),
  updated_at               timestamptz NOT NULL DEFAULT now(),
  -- 0012: the instructor confirmed the class in the portal.
  confirmed_at             timestamptz,
  confirmed_by_user_id     bigint REFERENCES user_accounts (id),
  -- 0025: reminders to confirm (from confirm_days_before out, every confirm_reminder_hours).
  confirm_reminders_sent   integer NOT NULL DEFAULT 0 CHECK (confirm_reminders_sent >= 0),
  last_confirm_reminder_at timestamptz,
  -- 0026: when the Ops Hub unassigned the instructor (its action time), for the 24-hour pay rule.
  unassign_reported_at          timestamptz,
  unassign_reported_by_user_id  bigint REFERENCES user_accounts (id),
  CHECK (status NOT IN ('released', 'removed') OR released_at IS NOT NULL),
  -- An instructor cannot teach two overlapping classes.
  CONSTRAINT assignments_no_instructor_clash
    EXCLUDE USING gist (instructor_id WITH =, session_range WITH &&) WHERE (status = 'assigned')
);
-- One lead and at most one co-instructor (helper instructor) per class; certified helpers have their own limit
-- (the certified_helper_max setting, trg_certified_helper_rules).
CREATE UNIQUE INDEX assignments_one_per_role ON assignments (session_id, role)
  WHERE status = 'assigned' AND role IN ('lead', 'co');
CREATE INDEX assignments_instructor_idx ON assignments (instructor_id, status);
COMMENT ON TABLE assignments IS '[OWNED from portal launch; MIRROR: Airtable before] Who teaches a class, as lead or co-instructor, and the certified helpers on an Instructor Training class. Written back to Airtable.';

CREATE TABLE pay_records (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  assignment_id   bigint NOT NULL UNIQUE REFERENCES assignments (id),
  instructor_id   bigint NOT NULL REFERENCES instructors (id),
  session_id      bigint NOT NULL REFERENCES sessions (id),
  role            text NOT NULL CHECK (role IN ('lead', 'co', 'certified_helper')),
  amount_cents    integer NOT NULL CHECK (amount_cents >= 0),
  status          text NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'approved', 'exported', 'paid', 'void')),
  qbo_reference   text,              -- bill / line id once the billing pipeline has it
  exported_at     timestamptz,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now()
);

-- 0014: extra pay beside a class's pay record (the Ops Hub's Special Pay lines)
CREATE TABLE pay_adjustments (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  instructor_id       bigint NOT NULL REFERENCES instructors (id),
  session_id          bigint REFERENCES sessions (id),
  pay_record_id       bigint REFERENCES pay_records (id),
  kind                text NOT NULL CHECK (kind IN ('extra_pay', 'travel', 'helper', 'correction', 'other')),
  amount_cents        integer NOT NULL CHECK (amount_cents <> 0),
  reason              text NOT NULL CHECK (length(trim(reason)) > 0),
  status              text NOT NULL DEFAULT 'to_pay' CHECK (status IN ('to_pay', 'paid', 'void')),
  paid_at             timestamptz,
  created_by_user_id  bigint NOT NULL REFERENCES user_accounts (id),
  decided_by_user_id  bigint REFERENCES user_accounts (id),
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pay_adjustments_paid_complete CHECK (status <> 'paid' OR paid_at IS NOT NULL)
);
CREATE INDEX pay_adjustments_status_idx ON pay_adjustments (status, created_at);
CREATE INDEX pay_adjustments_instructor_idx ON pay_adjustments (instructor_id);
COMMENT ON TABLE pay_adjustments IS '[OWNED] Extra pay beside a class''s pay record (the Ops Hub''s Special Pay lines; replaces adding it to Enrollware''s Hours field).';
CREATE INDEX pay_records_status_idx ON pay_records (status, created_at);
CREATE INDEX pay_records_instructor_idx ON pay_records (instructor_id, created_at);
COMMENT ON TABLE pay_records IS '[OWNED until export; then REF: QuickBooks Online] One pay record per instructor per completed class.';

CREATE TABLE attendance_marks (
  id                       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  registration_id          bigint NOT NULL REFERENCES registrations (id),
  mark                     text NOT NULL CHECK (mark IN ('checked_in', 'complete', 'no_show', 'cleared')),
  marked_by_assignment_id  bigint REFERENCES assignments (id),   -- which instructor (lead or co)
  marked_by_user_id       bigint REFERENCES user_accounts (id),
  marked_at                timestamptz NOT NULL DEFAULT now(),
  CHECK (num_nonnulls(marked_by_assignment_id, marked_by_user_id) = 1)   -- instructors mark through their assignment
);
CREATE INDEX attendance_marks_reg_idx ON attendance_marks (registration_id, marked_at);
COMMENT ON TABLE attendance_marks IS '[OWNED] Append-only check-in and Complete / No Show marks; each records who made it. registrations.status holds the current outcome.';

-- 0012: running without Enrollware (roster signatures, instructor requests, Enrollware import).
-- Students sign the roster on class day ------------------------------------------------------------------
-- The signature is the pen's path as SVG path data ("M10 20 L12 22 ..."), drawn on the instructor's device.
CREATE TABLE roster_signatures (
  registration_id             bigint PRIMARY KEY REFERENCES registrations (id),
  session_id                  bigint NOT NULL REFERENCES sessions (id),
  signed_name                 text NOT NULL CHECK (length(trim(signed_name)) >= 2),
  signature_path              text NOT NULL CHECK (signature_path ~ '^M[0-9MLml .,-]+$' AND length(signature_path) <= 100000),
  signed_at                   timestamptz NOT NULL DEFAULT now(),
  collected_by_assignment_id  bigint REFERENCES assignments (id),
  collected_by_user_id        bigint REFERENCES user_accounts (id),
  ip                          inet,
  user_agent                  text,
  CHECK (num_nonnulls(collected_by_assignment_id, collected_by_user_id) = 1)
);
CREATE INDEX roster_signatures_session_idx ON roster_signatures (session_id);
COMMENT ON TABLE roster_signatures IS 'Each student''s signature on the class roster, collected on class day on the instructor''s device.';

CREATE FUNCTION trg_signature_matches_seat() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM registrations r WHERE r.id = NEW.registration_id AND r.session_id = NEW.session_id
                    AND r.status IN ('confirmed', 'awaiting_payment', 'completed')) THEN
    RAISE EXCEPTION 'Only a student booked in this class can sign its roster.' USING ERRCODE = 'check_violation';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM sessions s WHERE s.id = NEW.session_id AND s.status <> 'cancelled') THEN
    RAISE EXCEPTION 'This class was cancelled.' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER roster_signatures_seat BEFORE INSERT OR UPDATE ON roster_signatures
  FOR EACH ROW EXECUTE FUNCTION trg_signature_matches_seat();

-- Instructors' availability changes and "can't teach" notices --------------------------------------------
-- Airtable keeps the instructor's availability and who teaches each class; the booking app only collects
-- what the instructor asks for, and the Ops Hub applies it in Airtable and closes the request.

-- The upcoming classes this instructor is assigned to that a new availability would rule out:
-- away on the day, a day of the week they no longer give, or a time of day they no longer give
-- (Morning before noon, Afternoon until 5 pm, Evening after). Empty days or times = unchanged.
CREATE FUNCTION instructor_availability_conflicts(p_instructor_id bigint, p_days text[], p_times text[],
                                                             p_away_from date, p_away_to date)
RETURNS TABLE (assignment_id bigint, session_id bigint, why text) LANGUAGE sql STABLE AS $$
  SELECT x.assignment_id, x.session_id, x.why FROM (
    SELECT a.id AS assignment_id, s.id AS session_id,
           CASE WHEN p_away_from IS NOT NULL AND s.local_date BETWEEN p_away_from AND coalesce(p_away_to, p_away_from)
                  THEN 'away'
                WHEN cardinality(coalesce(p_days, '{}')) > 0
                     AND NOT (to_char(timezone(s.time_zone, s.starts_at), 'Dy') = ANY (p_days)) THEN 'day'
                WHEN cardinality(coalesce(p_times, '{}')) > 0
                     AND NOT ((CASE WHEN extract(hour FROM timezone(s.time_zone, s.starts_at)) < 12 THEN 'Morning'
                                    WHEN extract(hour FROM timezone(s.time_zone, s.starts_at)) < 17 THEN 'Afternoon'
                                    ELSE 'Evening' END) = ANY (p_times)) THEN 'time'
           END AS why
      FROM assignments a JOIN sessions s ON s.id = a.session_id
     WHERE a.instructor_id = p_instructor_id AND a.status = 'assigned'
       AND s.status = 'scheduled' AND s.starts_at > now()
  ) x WHERE x.why IS NOT NULL
$$;

CREATE TABLE instructor_requests (
  id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  instructor_id         bigint NOT NULL REFERENCES instructors (id),
  kind                  text NOT NULL CHECK (kind IN ('availability', 'cant_teach')),
  assignment_id         bigint REFERENCES assignments (id),
  availability_request_id bigint REFERENCES instructor_requests (id),  -- the availability change a notice came with
  reason                text,
  details               jsonb NOT NULL DEFAULT '{}',
  status                text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'dismissed', 'withdrawn')),
  created_by_user_id    bigint NOT NULL REFERENCES user_accounts (id),
  created_at            timestamptz NOT NULL DEFAULT now(),
  handled_by_user_id    bigint REFERENCES user_accounts (id),
  handled_at            timestamptz,
  handled_note          text,
  updated_at            timestamptz NOT NULL DEFAULT now(),
  -- 0025: an approved availability change written to Airtable's Instructors table, or why it couldn't be.
  airtable_written_at   timestamptz,
  airtable_problem      text,
  CHECK (kind <> 'cant_teach' OR (assignment_id IS NOT NULL AND length(trim(coalesce(reason, ''))) >= 3)),
  CHECK (kind <> 'availability' OR assignment_id IS NULL),
  CHECK (status NOT IN ('done', 'dismissed') OR (handled_by_user_id IS NOT NULL AND handled_at IS NOT NULL))
);
CREATE UNIQUE INDEX instructor_requests_one_open_notice
  ON instructor_requests (assignment_id) WHERE kind = 'cant_teach' AND status = 'open';
CREATE INDEX instructor_requests_open_idx ON instructor_requests (status, kind, created_at);
COMMENT ON TABLE instructor_requests IS 'What instructors ask NBC from the portal: availability changes and "can''t teach this class" notices. The Ops Hub applies them in Airtable and closes them.';

-- An availability change must say, for every assigned class it would rule out, whether the instructor still
-- teaches it ("keep") or can't ("cant_teach", which comes with a notice). Nothing is unassigned by itself.
CREATE FUNCTION trg_instructor_request_rules() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  missing integer;
BEGIN
  IF NEW.kind = 'cant_teach' AND TG_OP = 'INSERT' THEN
    IF NOT EXISTS (SELECT 1 FROM assignments a JOIN sessions s ON s.id = a.session_id
                    WHERE a.id = NEW.assignment_id AND a.instructor_id = NEW.instructor_id
                      AND a.status = 'assigned' AND s.status = 'scheduled') THEN
      RAISE EXCEPTION 'You can only send this for a class you''re assigned to that is still on.'
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  IF NEW.kind = 'availability' AND TG_OP = 'INSERT' THEN
    SELECT count(*) INTO missing
      FROM instructor_availability_conflicts(
             NEW.instructor_id,
             ARRAY(SELECT jsonb_array_elements_text(coalesce(NEW.details -> 'available_days', '[]'))),
             ARRAY(SELECT jsonb_array_elements_text(coalesce(NEW.details -> 'available_times', '[]'))),
             NULLIF(NEW.details ->> 'away_from', '')::date, NULLIF(NEW.details ->> 'away_to', '')::date) c
     WHERE NOT (coalesce(NEW.details -> 'classes', '{}') ? c.assignment_id::text
                AND NEW.details -> 'classes' ->> c.assignment_id::text IN ('keep', 'cant_teach'));
    IF missing > 0 THEN
      RAISE EXCEPTION 'This change clashes with % class(es) you''re assigned to. Say for each one whether you''ll still teach it or tell NBC you can''t.', missing
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER instructor_requests_rules BEFORE INSERT ON instructor_requests
  FOR EACH ROW EXECUTE FUNCTION trg_instructor_request_rules();

-- Enrollware's registrations, imported at cutover --------------------------------------------------------
CREATE TABLE enrollware_imports (
  id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  file_name            text NOT NULL,
  rows_total           integer NOT NULL CHECK (rows_total >= 0),
  sent_to_ghl          boolean NOT NULL DEFAULT false,
  summary              jsonb NOT NULL DEFAULT '{}',
  imported_by_user_id  bigint NOT NULL REFERENCES user_accounts (id),
  created_at           timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE enrollware_imports IS 'Each Enrollware export loaded at cutover, and what came of it.';

CREATE TABLE enrollware_import_rows (
  id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  import_id            bigint NOT NULL REFERENCES enrollware_imports (id) ON DELETE CASCADE,
  row_number           integer NOT NULL CHECK (row_number > 0),
  row_key              text NOT NULL,                -- Enrollware class id + student, the same in every export
  outcome              text NOT NULL CHECK (outcome IN ('imported', 'waitlisted', 'already_imported', 'skipped',
                                                        'unmatched', 'refused')),
  reason               text,
  enrollware_class_ref text,
  session_id           bigint REFERENCES sessions (id),
  registration_id      bigint REFERENCES registrations (id),
  waitlist_entry_id    bigint REFERENCES waitlist_entries (id),
  created_at           timestamptz NOT NULL DEFAULT now(),
  CHECK (outcome <> 'imported' OR registration_id IS NOT NULL),
  CHECK (outcome <> 'waitlisted' OR waitlist_entry_id IS NOT NULL)
);
CREATE UNIQUE INDEX enrollware_import_rows_once
  ON enrollware_import_rows (row_key) WHERE outcome IN ('imported', 'waitlisted');
CREATE INDEX enrollware_import_rows_import_idx ON enrollware_import_rows (import_id, outcome);
COMMENT ON TABLE enrollware_import_rows IS 'Each row of an Enrollware export: the seat or waiting-list place it became, or why not. A student is imported once, however many exports are loaded.';



-- =============================================================================
-- 9b. VENDOR RECRUITING (0015, 0016): applications from /become-a-vendor
-- =============================================================================
-- Statuses ---------------------------------------------------------------------------------------------------------
-- The built-in statuses are the build spec's (db/seed.sql); they can't be renamed, moved to another stage, switched
-- off or deleted (only their wording for the applicant and the staff note can change). Admins add custom statuses,
-- each in one of the fixed stages, which decides what the applicant can do and whether the automatic checks may
-- move it.
CREATE TABLE vendor_application_statuses (
  code                    text PRIMARY KEY CHECK (code ~ '^[a-z][a-z0-9_]{1,39}$'),
  label                   text NOT NULL CHECK (length(btrim(label)) BETWEEN 1 AND 60),
  stage                   text NOT NULL CHECK (stage IN (
                            'checking',               -- the automatic checks are working on it
                            'waiting_on_applicant',   -- the applicant has something to do (upload a new document)
                            'with_staff',             -- Vendor Relations has something to decide
                            'approved',               -- verified; onboarding call and signing
                            'active',                 -- an active vendor instructor
                            'closed')),               -- ended: not eligible, declined, withdrawn
  applicant_message       text NOT NULL CHECK (length(btrim(applicant_message)) > 0),   -- what the applicant reads
  staff_note              text,                                 -- what it means and when to use it (staff only)
  built_in                boolean NOT NULL DEFAULT false,
  active                  boolean NOT NULL DEFAULT true,         -- a switched-off custom status can't be chosen
  sort_order              integer NOT NULL DEFAULT 500,
  created_by_user_id      bigint REFERENCES user_accounts (id),
  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT vendor_application_statuses_custom_by CHECK (built_in OR created_by_user_id IS NOT NULL)
);
CREATE UNIQUE INDEX vendor_application_statuses_label_key ON vendor_application_statuses (lower(btrim(label)));
COMMENT ON TABLE vendor_application_statuses IS '[OWNED] The vendor application statuses: the build spec''s built-in list, plus custom ones admins add in a fixed stage.';

CREATE FUNCTION trg_vendor_status_built_in_fixed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF OLD.built_in THEN
      RAISE EXCEPTION 'Built-in vendor application statuses can''t be deleted' USING ERRCODE = 'check_violation';
    END IF;
    RETURN OLD;
  END IF;
  IF NEW.code <> OLD.code THEN
    RAISE EXCEPTION 'A vendor application status keeps its code' USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.built_in <> OLD.built_in THEN
    RAISE EXCEPTION 'A status can''t become built-in or stop being built-in' USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.built_in AND (NEW.label <> OLD.label OR NEW.stage <> OLD.stage OR NOT NEW.active
                       OR NEW.sort_order <> OLD.sort_order) THEN
    RAISE EXCEPTION 'Built-in statuses keep their name, stage and place; only their messages can change'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER vendor_application_statuses_built_in_fixed BEFORE UPDATE OR DELETE ON vendor_application_statuses
  FOR EACH ROW EXECUTE FUNCTION trg_vendor_status_built_in_fixed();

-- Applications -------------------------------------------------------------------------------------------------
-- One row per submitted application. The application itself only ever sets 'applied'; the document checks
-- (app/vendor_checks.py) and Vendor Relations move it on.
CREATE TABLE vendor_applications (
  id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id               uuid NOT NULL DEFAULT gen_random_uuid() UNIQUE,
  reference               text NOT NULL UNIQUE,                 -- shown to the applicant, e.g. VA-7K3M9Q
  status                  text NOT NULL DEFAULT 'applied',
  path                    text NOT NULL CHECK (path IN ('vendor', 'vendor_associate')),
  -- About you
  first_name              text NOT NULL CHECK (length(trim(first_name)) > 0),
  last_name               text NOT NULL CHECK (length(trim(last_name)) > 0),
  email                   text NOT NULL CHECK (email ~ '^[^@\s]+@[^@\s]+\.[^@\s]+$'),
  phone                   text NOT NULL CHECK (length(regexp_replace(phone, '\D', '', 'g')) >= 10),
  heard_from              text NOT NULL,
  referred_by             text,
  -- Where they'll teach from (the 2-hour drive check)
  address_line1           text NOT NULL,
  address_line2           text,
  city                    text NOT NULL,
  state_code              text NOT NULL CHECK (state_code ~ '^[A-Z]{2}$'),
  postal_code             text NOT NULL,
  country_code            text NOT NULL DEFAULT 'US',
  will_drive_two_hours    boolean NOT NULL,                     -- up to 2 hours, no mileage, tolls or parking
  nearest_site_id         bigint REFERENCES sites (id),          -- set by the drive check
  drive_minutes           integer CHECK (drive_minutes >= 0),
  -- Certifications
  instructor_stage        text NOT NULL CHECK (instructor_stage IN (
                            'not_certified', 'part_time_years', 'newer_part_time', 'full_time')),
  certifying_orgs         text[] NOT NULL DEFAULT '{}' CHECK (certifying_orgs <@ ARRAY['ARC', 'AHA', 'HSI']),
  courses                 text[] NOT NULL DEFAULT '{}',
  red_cross_login_email   text,
  arc_2025_update         boolean,
  aha_2025_update         boolean,
  -- Equipment (the counts the applicant gives; the photo check compares them with what it sees)
  adult_manikins          integer NOT NULL CHECK (adult_manikins >= 0),
  infant_manikins         integer NOT NULL CHECK (infant_manikins >= 0),
  aed_trainers            integer NOT NULL CHECK (aed_trainers >= 0),
  limb_trainers           integer NOT NULL CHECK (limb_trainers >= 0),   -- or pool noodles
  adult_bvms              integer CHECK (adult_bvms >= 0),
  infant_bvms             integer CHECK (infant_bvms >= 0),
  has_laptop_hdmi         boolean NOT NULL,
  has_printer             boolean NOT NULL,
  -- Goals
  long_term_goal          text NOT NULL,
  support_wanted          text[] NOT NULL DEFAULT '{}',
  background              text NOT NULL CHECK (length(trim(background)) > 0),
  -- How they got here
  video_watched_at        timestamptz,
  attested_at             timestamptz NOT NULL,                  -- "everything here is true; you may verify it"
  source_page             text,                                  -- the page the form was embedded on
  client_ip               inet,
  submitted_at            timestamptz NOT NULL DEFAULT now(),
  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now(),
  -- Review (0016)
  status_changed_at       timestamptz NOT NULL DEFAULT now(),
  user_account_id         bigint REFERENCES user_accounts (id),       -- the applicant's own account
  follow_token_hash       bytea,                       -- sha256 of the one-time "follow your application" link
  follow_token_expires_at timestamptz,
  date_of_birth           date,                        -- read from the driver's license (build spec)
  checks_done_at          timestamptz,                 -- when every current document had been checked
  handbook_read_at        timestamptz,                 -- "I've read the Instructor Handbook" (0018)
  -- Consent, terms and the electronic signature (0019)
  documents_consent_at    timestamptz,                 -- ticked "how my documents are stored and read"
  signature_name          text,                        -- the full name typed as the signature
  signed_at               timestamptz,
  responsibilities_signed_at timestamptz,              -- the Professional Responsibilities Agreement, e-signed
  terms_version           text,                        -- which agreement text they signed (a short hash)
  sms_transactional       boolean NOT NULL DEFAULT false,
  sms_marketing           boolean NOT NULL DEFAULT false,
  CONSTRAINT vendor_applications_signed CHECK ((signature_name IS NULL) = (signed_at IS NULL)),
  CONSTRAINT vendor_applications_red_cross_login CHECK (
    NOT ('ARC' = ANY (certifying_orgs)) OR red_cross_login_email IS NOT NULL),
  CONSTRAINT vendor_applications_status_fkey FOREIGN KEY (status) REFERENCES vendor_application_statuses (code),
  CONSTRAINT vendor_applications_follow_token CHECK ((follow_token_hash IS NULL) = (follow_token_expires_at IS NULL))
);
CREATE INDEX vendor_applications_status_idx ON vendor_applications (status, submitted_at DESC);
CREATE INDEX vendor_applications_email_idx ON vendor_applications (lower(email));
CREATE UNIQUE INDEX vendor_applications_follow_token_key ON vendor_applications (follow_token_hash)
  WHERE follow_token_hash IS NOT NULL;
CREATE INDEX vendor_applications_account_idx ON vendor_applications (user_account_id)
  WHERE user_account_id IS NOT NULL;
COMMENT ON TABLE vendor_applications IS '[OWNED until the recruiting base takes it] 1099 vendor instructor applications from /become-a-vendor (replaces the old vendor form); the Vendor + Associate choice, the 2-hour drive commitment, certifications, equipment and goals.';

-- A status that's switched off can't be newly set; the time of each change is kept.
CREATE FUNCTION trg_vendor_application_status() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'INSERT' OR NEW.status IS DISTINCT FROM OLD.status THEN
    IF NOT EXISTS (SELECT 1 FROM vendor_application_statuses WHERE code = NEW.status AND active) THEN
      RAISE EXCEPTION 'The status % is switched off', NEW.status USING ERRCODE = 'check_violation';
    END IF;
    NEW.status_changed_at := now();
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER vendor_applications_status BEFORE INSERT OR UPDATE OF status ON vendor_applications
  FOR EACH ROW EXECUTE FUNCTION trg_vendor_application_status();

-- Their uploads ------------------------------------------------------------------------------------------------
-- Each upload goes in its own typed slot, so a W-9 can't land in the resume field. The file itself is kept here
-- (bytea) until file storage is chosen. Claude reads each one (app/vendor_checks.py); code decides the result.
-- A document the applicant uploads again replaces the old one (replaced_at), which is kept.
CREATE TABLE vendor_application_documents (
  id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  vendor_application_id   bigint NOT NULL REFERENCES vendor_applications (id) ON DELETE CASCADE,
  doc_type                text NOT NULL CHECK (doc_type IN (
                            'resume', 'drivers_license', 'instructor_cert', 'cert_update', 'equipment_photo',
                            'background_check', 'w9', 'liability_insurance',
                            'responsibilities_agreement')),   -- the signed Professional Responsibilities Agreement
  cert_key                text CHECK (cert_key ~ '^(arc|aha|hsi)_[a-z0-9_]+$'),   -- the old labeled slot (before 0019)
  stated_expires_on       date,                                  -- the expiry date the applicant typed
  file_name               text NOT NULL,
  content_type            text NOT NULL CHECK (content_type IN (
                            'application/pdf', 'image/jpeg', 'image/png', 'image/heic', 'image/heif', 'image/webp')),
  size_bytes              integer NOT NULL CHECK (size_bytes > 0 AND size_bytes <= 15728640),
  sha256                  text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  data                    bytea NOT NULL,
  check_status            text NOT NULL DEFAULT 'received' CHECK (check_status IN (
                            'received', 'passed', 'failed', 'in_review')),
  check_reason            text,
  checked_at              timestamptz,
  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now(),
  -- Checks and replacements (0016)
  check_details           jsonb,          -- the fields the check read (never ID, Social Security or tax numbers)
  expires_on              date,           -- the expiry date read from the document
  source                  text NOT NULL DEFAULT 'application',
  replaces_document_id    bigint REFERENCES vendor_application_documents (id),
  replaced_at             timestamptz,    -- set when the applicant uploads a new one in its place
  decided_by_user_id      bigint REFERENCES user_accounts (id),   -- staff decided it by hand
  stated_details          jsonb,          -- certificates as the applicant confirmed or corrected them (0019)
  CONSTRAINT vendor_application_documents_cert_typed CHECK (
    cert_key IS NULL OR doc_type IN ('instructor_cert', 'cert_update')),
  CONSTRAINT vendor_application_documents_checked CHECK (
    check_status = 'received' OR checked_at IS NOT NULL),
  CONSTRAINT vendor_application_documents_source_check CHECK (source IN ('application', 'resubmission')),
  CONSTRAINT vendor_application_documents_resubmitted CHECK (replaces_document_id IS NULL OR source = 'resubmission')
);
CREATE INDEX vendor_application_documents_app_idx ON vendor_application_documents (vendor_application_id);
CREATE INDEX vendor_application_documents_check_idx ON vendor_application_documents (check_status, created_at);
CREATE INDEX vendor_application_documents_current_idx ON vendor_application_documents (vendor_application_id)
  WHERE replaced_at IS NULL;
COMMENT ON TABLE vendor_application_documents IS '[OWNED until the recruiting base takes it] The files a vendor applicant uploads, one typed slot each, with the automatic check''s result.';

-- What Claude read from a certificate file the moment it was uploaded, before the application is sent (0019).
-- Keyed by the file's hash: the check after sending uses this reading instead of reading the file again.
CREATE TABLE certificate_readings (
  sha256                  text PRIMARY KEY CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  details                 jsonb NOT NULL,          -- every certificate in the file (never ID or certificate numbers)
  usage                   jsonb,                   -- model, tokens, cost, time
  client_ip               inet,                    -- for the hourly limit on readings from one address
  email                   text,                    -- the applicant's email, when step 3 had it
  bridge_needed           boolean NOT NULL DEFAULT false,   -- no Red Cross instructor certificate in it
  created_at              timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX certificate_readings_ip_idx ON certificate_readings (client_ip, created_at);
CREATE INDEX certificate_readings_created_idx ON certificate_readings (created_at);
COMMENT ON TABLE certificate_readings IS '[OWNED] What the document reader found in an instructor certificate file at upload time, by file hash; reused by the check after the application is sent.';

-- History and notes ------------------------------------------------------------------------------------------------
-- Every status change, check result, staff decision and note. A status change made by staff carries a note.
CREATE TABLE vendor_application_events (
  id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  vendor_application_id   bigint NOT NULL REFERENCES vendor_applications (id) ON DELETE CASCADE,
  kind                    text NOT NULL CHECK (kind IN (
                            'submitted', 'status', 'note', 'check', 'document_decision', 'upload', 'account')),
  from_status             text REFERENCES vendor_application_statuses (code),
  to_status               text REFERENCES vendor_application_statuses (code),
  document_id             bigint REFERENCES vendor_application_documents (id) ON DELETE SET NULL,
  note                    text,
  for_applicant           boolean NOT NULL DEFAULT false,      -- shown on the applicant's page
  actor_user_id           bigint REFERENCES user_accounts (id), -- NULL: the automatic checks, or the applicant
  created_at              timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT vendor_application_events_status CHECK (kind <> 'status' OR to_status IS NOT NULL),
  CONSTRAINT vendor_application_events_staff_note CHECK (
    kind NOT IN ('status', 'note', 'document_decision') OR actor_user_id IS NULL
    OR length(btrim(coalesce(note, ''))) > 0)
);
CREATE INDEX vendor_application_events_app_idx ON vendor_application_events (vendor_application_id, created_at);
COMMENT ON TABLE vendor_application_events IS '[LEDGER] What happened to each vendor application: status changes (with the staff note), check results, document decisions, uploads and notes.';

-- The Associate Partner application (0018): its own track, run by the Associate Partner program. Sent from the same
-- form as the vendor application (vendor_application_id: the one sent with it), alone, or later from the account
-- page: application -> call with Gaven -> requirements -> forwarded to the American Red Cross -> Red Cross agreement
-- -> finalized.
CREATE TABLE associate_applications (
  id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id               uuid NOT NULL DEFAULT gen_random_uuid() UNIQUE,
  reference               text NOT NULL UNIQUE CHECK (reference ~ '^AP-[A-Z0-9]{6}$'),   -- shown to the applicant
  status                  text NOT NULL DEFAULT 'applied' CHECK (status IN (
                            'applied',              -- sent; Gaven calls next
                            'call_booked',          -- the call with Gaven is booked
                            'requirements',         -- after the call: the applicant completes the requirements
                            'forwarded',            -- sent to the American Red Cross, who contact the applicant
                            'red_cross_signed',     -- the Red Cross Associate agreement is signed; we finalize
                            'active',               -- an Associate Partner
                            'not_approved',         -- closed: not moving forward
                            'withdrawn')),          -- closed: the applicant withdrew
  vendor_application_id   bigint REFERENCES vendor_applications (id) ON DELETE SET NULL,
  user_account_id         bigint REFERENCES user_accounts (id),
  -- About them (a copy of what they typed: an Associate-only applicant has no vendor application)
  first_name              text NOT NULL CHECK (length(trim(first_name)) > 0),
  last_name               text NOT NULL CHECK (length(trim(last_name)) > 0),
  email                   text NOT NULL CHECK (email ~ '^[^@\s]+@[^@\s]+\.[^@\s]+$'),
  phone                   text NOT NULL CHECK (length(regexp_replace(phone, '\D', '', 'g')) >= 10),
  heard_from              text,
  referred_by             text,
  city                    text NOT NULL,
  state_code              text NOT NULL CHECK (state_code ~ '^[A-Z]{2}$'),
  postal_code             text NOT NULL,
  -- Their instructor certifications (Red Cross: pathway 1; AHA or HSI: the Bridge course first)
  instructor_stage        text NOT NULL CHECK (instructor_stage IN (
                            'not_certified', 'part_time_years', 'newer_part_time', 'full_time')),
  certifying_orgs         text[] NOT NULL DEFAULT '{}' CHECK (certifying_orgs <@ ARRAY['ARC', 'AHA', 'HSI']),
  courses                 text[] NOT NULL DEFAULT '{}',
  red_cross_login_email   text,
  -- Their business
  business_name           text NOT NULL CHECK (length(trim(business_name)) > 0),
  business_website        text,
  business_status         text NOT NULL CHECK (business_status IN ('running', 'starting')),
  yearly_students         text NOT NULL CHECK (yearly_students IN ('under_100', '100_499', '500_1999', '2000_plus')),
  call_times              text[] NOT NULL DEFAULT '{}' CHECK (call_times <@ ARRAY['mornings', 'afternoons', 'evenings']),
  questions               text,                                -- anything they want Gaven to know
  -- How they got here
  video_watched_at        timestamptz,
  attested_at             timestamptz NOT NULL,
  source_page             text,
  client_ip               inet,
  follow_token_hash       bytea,                               -- the one-time sign-in link after sending from a frame
  follow_token_expires_at timestamptz,
  submitted_at            timestamptz NOT NULL DEFAULT now(),
  status_changed_at       timestamptz NOT NULL DEFAULT now(),
  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now(),
  -- The ARC Associate Agreement form's fields, terms and signature (0019)
  certs_last_year         integer CHECK (certs_last_year IS NULL OR certs_last_year BETWEEN 0 AND 1000000),
  liability_insurance     text CHECK (liability_insurance IN ('yes', 'by_agreement')),
  red_cross_instructor    text CHECK (red_cross_instructor IN ('yes', 'will_bridge')),
  growth_support          text CHECK (growth_support IN (
                            'certifications_only', 'group_calls', 'marketing', 'operations', 'other')),
  growth_support_other    text,
  signature_name          text,
  signed_at               timestamptz,
  terms_version           text,
  sms_transactional       boolean NOT NULL DEFAULT false,
  sms_marketing           boolean NOT NULL DEFAULT false,
  CONSTRAINT associate_applications_signed CHECK ((signature_name IS NULL) = (signed_at IS NULL)),
  CONSTRAINT associate_applications_red_cross_login CHECK (
    NOT ('ARC' = ANY (certifying_orgs)) OR red_cross_login_email IS NOT NULL),
  CONSTRAINT associate_applications_follow_token CHECK ((follow_token_hash IS NULL) = (follow_token_expires_at IS NULL))
);
-- One open Associate Partner application per email.
CREATE UNIQUE INDEX associate_applications_one_open ON associate_applications (lower(email))
  WHERE status NOT IN ('not_approved', 'withdrawn');
CREATE UNIQUE INDEX associate_applications_follow_token_key ON associate_applications (follow_token_hash)
  WHERE follow_token_hash IS NOT NULL;
CREATE INDEX associate_applications_account_idx ON associate_applications (user_account_id)
  WHERE user_account_id IS NOT NULL;
CREATE INDEX associate_applications_vendor_idx ON associate_applications (vendor_application_id)
  WHERE vendor_application_id IS NOT NULL;

CREATE FUNCTION trg_associate_application_status() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.status IS DISTINCT FROM OLD.status THEN
    NEW.status_changed_at := now();
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER associate_applications_status BEFORE UPDATE OF status ON associate_applications
  FOR EACH ROW EXECUTE FUNCTION trg_associate_application_status();

-- Every status change (staff ones with a note) and note.
CREATE TABLE associate_application_events (
  id                        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  associate_application_id  bigint NOT NULL REFERENCES associate_applications (id) ON DELETE CASCADE,
  kind                      text NOT NULL CHECK (kind IN ('submitted', 'status', 'note', 'account')),
  from_status               text,
  to_status                 text,
  note                      text,
  for_applicant             boolean NOT NULL DEFAULT false,      -- shown on the applicant's page
  actor_user_id             bigint REFERENCES user_accounts (id), -- NULL: the applicant, or the system
  created_at                timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT associate_application_events_status CHECK (kind <> 'status' OR to_status IS NOT NULL),
  CONSTRAINT associate_application_events_staff_note CHECK (
    kind NOT IN ('status', 'note') OR actor_user_id IS NULL OR length(btrim(coalesce(note, ''))) > 0)
);
CREATE INDEX associate_application_events_app_idx ON associate_application_events (associate_application_id, created_at);
COMMENT ON TABLE associate_application_events IS '[LEDGER] What happened to each Associate Partner application: status changes (with the staff note) and notes.';

-- The documents vendor applicants download before their onboarding call (0018): a link, or a PDF uploaded on
-- Recruiting settings.
CREATE TABLE vendor_form_downloads (
  code                    text PRIMARY KEY CHECK (code IN ('w9', 'instructor_handbook', 'responsibilities_agreement')),
  label                   text NOT NULL CHECK (length(btrim(label)) > 0),
  sort_order              integer NOT NULL DEFAULT 100,
  link_url                text CHECK (link_url ~ '^https://'),
  file_name               text,
  content_type            text CHECK (content_type = 'application/pdf'),
  size_bytes              integer CHECK (size_bytes > 0 AND size_bytes <= 20971520),
  sha256                  text CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  data                    bytea,
  updated_by_user_id      bigint REFERENCES user_accounts (id),
  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT vendor_form_downloads_file CHECK (
    (data IS NULL) = (file_name IS NULL) AND (data IS NULL) = (content_type IS NULL)
    AND (data IS NULL) = (size_bytes IS NULL) AND (data IS NULL) = (sha256 IS NULL)),
  CONSTRAINT vendor_form_downloads_one_source CHECK (data IS NULL OR link_url IS NULL)
);

-- =============================================================================
-- 10. CONSENT AND NOTES
-- =============================================================================

CREATE TABLE consent_records (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  person_id           bigint REFERENCES people (id),
  email               citext,
  phone_e164          text,
  kind                text NOT NULL CHECK (kind IN (
                        'sms', 'email_marketing', 'terms', 'analytics_cookies', 'ad_cookies', 'enhanced_conversions')),
  granted             boolean NOT NULL,
  policy_version_id   bigint REFERENCES policy_versions (id),   -- exact wording shown
  source              text NOT NULL CHECK (source IN ('waitlist_form', 'checkout', 'cookie_banner', 'console')),
  order_id            bigint REFERENCES orders (id),
  waitlist_entry_id   bigint REFERENCES waitlist_entries (id),
  ip                  inet,
  user_agent          text,
  captured_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX consent_records_person_idx ON consent_records (person_id, kind, captured_at);
COMMENT ON TABLE consent_records IS '[OWNED] Proof of consent as captured (who, what wording, when, where). GHL gets the resulting DND/opt-in state; the evidence stays here.';

ALTER TABLE waitlist_entries
  ADD CONSTRAINT waitlist_entries_sms_consent_fk FOREIGN KEY (sms_consent_id) REFERENCES consent_records (id);

CREATE TABLE notes (
  id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  person_id         bigint REFERENCES people (id),
  registration_id   bigint REFERENCES registrations (id),
  order_id          bigint REFERENCES orders (id),
  session_id        bigint REFERENCES sessions (id),
  author_user_id   bigint NOT NULL REFERENCES user_accounts (id),
  body              text NOT NULL CHECK (length(trim(body)) > 0),
  created_at        timestamptz NOT NULL DEFAULT now(),
  CHECK (num_nonnulls(person_id, registration_id, order_id, session_id) >= 1)
);
CREATE INDEX notes_person_idx ON notes (person_id);
CREATE INDEX notes_registration_idx ON notes (registration_id);
CREATE INDEX notes_order_idx ON notes (order_id);
CREATE INDEX notes_session_idx ON notes (session_id);
COMMENT ON TABLE notes IS '[OWNED] CS notes about bookings. Conversations (texts/emails) stay in GHL.';


-- =============================================================================
-- 11. SIGN-IN: SESSIONS AND ONE-TIME LINKS
-- =============================================================================

CREATE TABLE auth_sessions (
  token_hash       bytea PRIMARY KEY,               -- sha256 of the cookie value
  user_account_id  bigint NOT NULL REFERENCES user_accounts (id) ON DELETE CASCADE,
  identity_id      bigint REFERENCES user_identities (id),  -- which sign-in method was used
  active_role_code text REFERENCES roles (code),     -- dashboard currently shown (multi-role users switch)
  created_at       timestamptz NOT NULL DEFAULT now(),
  expires_at       timestamptz NOT NULL,
  last_seen_at     timestamptz NOT NULL DEFAULT now(),
  revoked_at       timestamptz,
  ip               inet,
  user_agent       text
);
CREATE INDEX auth_sessions_expiry_idx ON auth_sessions (expires_at);
CREATE INDEX auth_sessions_account_idx ON auth_sessions (user_account_id) WHERE revoked_at IS NULL;
COMMENT ON TABLE auth_sessions IS '[OWNED] Server-side sign-in sessions (revocable). Staff sign in through Microsoft 365; instructors through emailed links.';

CREATE TABLE action_tokens (
  id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  purpose            text NOT NULL CHECK (purpose IN (
                       'sign_in_link',        -- one-time sign-in link (instructors)
                       'waitlist_offer',      -- pay-for-your-offered-seat link
                       'rebook_choice',       -- pick-a-new-date link after a cancelled class
                       'phone_checkout',      -- CS payment link landing page
                       'account_invite',      -- someone booked you a seat: make your account
                       'class_change')),      -- 0026: accept the class that replaced yours
  token_hash         bytea NOT NULL UNIQUE,   -- only the hash is stored
  user_account_id    bigint REFERENCES user_accounts (id),
  registration_id    bigint REFERENCES registrations (id),
  waitlist_offer_id  bigint REFERENCES waitlist_offers (id),
  order_id           bigint REFERENCES orders (id),
  expires_at         timestamptz NOT NULL,
  used_at            timestamptz,
  created_at         timestamptz NOT NULL DEFAULT now(),
  CHECK (purpose <> 'sign_in_link' OR user_account_id IS NOT NULL),
  CHECK (purpose <> 'waitlist_offer'     OR waitlist_offer_id IS NOT NULL),
  CHECK (purpose <> 'rebook_choice'      OR registration_id IS NOT NULL),
  CHECK (purpose <> 'phone_checkout'     OR order_id IS NOT NULL),
  CONSTRAINT action_tokens_invite_has_registration CHECK (purpose <> 'account_invite' OR registration_id IS NOT NULL)
);
CREATE INDEX action_tokens_registration_idx ON action_tokens (registration_id) WHERE registration_id IS NOT NULL;
COMMENT ON TABLE action_tokens IS '[OWNED] Hashed one-time links sent by email or text.';


-- =============================================================================
-- 12. INTEGRATION LEDGER
-- =============================================================================

-- GHL OAuth tokens. They live in the database, not in Replit Secrets, because
-- every refresh returns a new refresh token that must be saved. Encrypted by
-- the app with a key from Secrets.
CREATE TABLE oauth_connections (
  id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  provider             text NOT NULL CHECK (provider IN ('ghl')),
  account_ref          text NOT NULL,                -- GHL locationId (sub-account)
  company_ref          text,                         -- GHL companyId (agency)
  access_token_enc     bytea NOT NULL,
  refresh_token_enc    bytea NOT NULL,
  key_version          smallint NOT NULL DEFAULT 1,  -- which encryption key
  scopes               text[] NOT NULL,
  access_expires_at    timestamptz NOT NULL,
  refreshed_at         timestamptz NOT NULL DEFAULT now(),
  installed_at         timestamptz NOT NULL DEFAULT now(),
  revoked_at           timestamptz,
  UNIQUE (provider, account_ref)
);
COMMENT ON TABLE oauth_connections IS '[LEDGER] Encrypted GHL OAuth tokens for the private Marketplace app.';

-- Maps engine states to GHL pipeline stages. Ids differ between the sandbox
-- and live sub-accounts, so they are data, not code.
CREATE TABLE ghl_stage_map (
  internal_state   text PRIMARY KEY CHECK (internal_state IN (
                     'waitlisted', 'booked', 'displaced', 'cancelled', 'completed', 'no_show')),
  pipeline_id      text NOT NULL,
  stage_id         text NOT NULL,
  stage_name       text NOT NULL,                 -- 'Waitlisted', 'Pending', 'Cancelled', 'Complete', 'No Show'
  updated_at       timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE ghl_stage_map IS '[REF: GHL] Engine state → GHL pipeline stage id.';

CREATE TABLE webhook_events (
  id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  provider           text NOT NULL CHECK (provider IN ('stripe', 'ghl')),
  event_id           text NOT NULL,               -- Stripe evt_...; GHL webhookId or body hash
  event_type         text NOT NULL,
  livemode           boolean,
  signature_valid    boolean NOT NULL,
  payload            jsonb,                       -- purged after the retention window
  payload_purged_at  timestamptz,
  status             text NOT NULL DEFAULT 'received'
                       CHECK (status IN ('received', 'processed', 'ignored', 'failed')),
  attempts           integer NOT NULL DEFAULT 0,
  error              text,
  received_at        timestamptz NOT NULL DEFAULT now(),
  processed_at       timestamptz,
  UNIQUE (provider, event_id)                     -- retries/duplicates are skipped
);
CREATE INDEX webhook_events_pending_idx ON webhook_events (received_at) WHERE status IN ('received', 'failed');
COMMENT ON TABLE webhook_events IS '[LEDGER] Every inbound webhook, de-duplicated by event id (Stripe retries 3 days, GHL up to 12 times).';

-- Transactional outbox: anything the engine must tell another platform is
-- written here in the same transaction as the change, then delivered by a
-- worker with retries. Failed rows are the console's "unsynced" list.
CREATE TABLE outbox_jobs (
  id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  target            text NOT NULL CHECK (target IN (
                      'ghl', 'airtable', 'stripe', 'meta_capi', 'google_ads', 'ga4', 'email', 'internal')),
  operation         text NOT NULL,     -- 'upsert_contact', 'create_opportunity', 'set_stage', 'expire_checkout', 'writeback_assignment', ...
  entity_type       text,
  entity_id         bigint,
  payload           jsonb NOT NULL DEFAULT '{}',
  idempotency_key   text NOT NULL UNIQUE,
  status            text NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending', 'running', 'succeeded', 'failed', 'dead', 'cancelled')),
  attempts          integer NOT NULL DEFAULT 0,
  max_attempts      integer NOT NULL DEFAULT 12,
  run_after         timestamptz NOT NULL DEFAULT now(),
  locked_at         timestamptz,
  locked_by         text,
  last_error        text,
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now(),
  completed_at      timestamptz
);
CREATE INDEX outbox_jobs_ready_idx ON outbox_jobs (run_after) WHERE status IN ('pending', 'failed');
CREATE INDEX outbox_jobs_entity_idx ON outbox_jobs (entity_type, entity_id);
COMMENT ON TABLE outbox_jobs IS '[LEDGER] Outbound integration queue (GHL, Airtable write-back, Stripe expire, Meta CAPI, Google Ads, email). Workers claim rows with FOR UPDATE SKIP LOCKED.';

CREATE TABLE integration_runs (
  id                     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind                   text NOT NULL CHECK (kind IN (
                           'airtable_sync', 'airtable_writeback', 'enrollment_snapshot',
                           'ghl_reconcile', 'stripe_reconcile', 'hold_expiry', 'waitlist_dispatch',
                           'waitlist_cutoff', 'coverage_scan', 'sitemap_build', 'data_retention',
                           'enrollware_import', 'kpi_rollup')),
  trigger                text NOT NULL CHECK (trigger IN ('schedule', 'button', 'manual', 'webhook')),
  triggered_by_user_id  bigint REFERENCES user_accounts (id),
  scope                  jsonb,              -- e.g. {"record_id":"rec..."} for a Sync-now button
  status                 text NOT NULL DEFAULT 'running'
                           CHECK (status IN ('running', 'succeeded', 'partial', 'failed')),
  stats                  jsonb,              -- {"seen":120,"created":3,"updated":7,"skipped":110}
  error                  text,
  started_at             timestamptz NOT NULL DEFAULT now(),
  finished_at            timestamptz
);
CREATE INDEX integration_runs_kind_idx ON integration_runs (kind, started_at DESC);
COMMENT ON TABLE integration_runs IS '[LEDGER] One row per background job run, for monitoring and the console''s job status.';

CREATE TABLE integration_issues (
  id                     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  run_id                 bigint REFERENCES integration_runs (id),
  source                 text NOT NULL CHECK (source IN ('airtable', 'ghl', 'stripe', 'engine')),
  severity               text NOT NULL CHECK (severity IN ('info', 'warning', 'error')),
  code                   text NOT NULL,      -- 'MISSING_START_TIME', 'ROOM_OVERLAP', 'GHL_STAGE_DRIFT', 'PAID_AFTER_HOLD_LAPSED', ...
  entity_type            text,
  entity_id              bigint,
  external_ref           text,               -- Airtable record id, GHL opportunity id, Stripe id
  message                text NOT NULL,
  details                jsonb,
  occurrences            integer NOT NULL DEFAULT 1,
  first_seen_at          timestamptz NOT NULL DEFAULT now(),
  last_seen_at           timestamptz NOT NULL DEFAULT now(),
  resolved_at            timestamptz,
  resolved_by_user_id   bigint REFERENCES user_accounts (id)
);
CREATE UNIQUE INDEX integration_issues_open_uniq ON integration_issues (source, code, COALESCE(external_ref, ''))
  WHERE resolved_at IS NULL;
COMMENT ON TABLE integration_issues IS '[LEDGER] Problems found by syncs and reconciliations (bad Airtable rows, stage drift in GHL, payment after a lapsed hold) for Bre / CS to fix.';

CREATE TABLE notifications (
  id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind                  text NOT NULL,       -- 'coverage_alert_21', 'demand_alert', 'sign_in_link', ...
  audience              text NOT NULL CHECK (audience IN ('staff', 'instructor', 'customer')),
  channel               text NOT NULL CHECK (channel IN ('email', 'sms', 'teams')),
  provider              text NOT NULL CHECK (provider IN ('ghl', 'email_service', 'teams_webhook')),
  recipient             text NOT NULL,
  subject_type          text,
  subject_id            bigint,
  dedupe_key            text NOT NULL UNIQUE,  -- e.g. 'coverage:123:14' → each alert sent once
  status                text NOT NULL DEFAULT 'queued'
                          CHECK (status IN ('queued', 'sent', 'failed', 'suppressed')),
  provider_message_id   text,
  error                 text,
  scheduled_for         timestamptz NOT NULL DEFAULT now(),
  sent_at               timestamptz,
  created_at            timestamptz NOT NULL DEFAULT now(),
  -- Anything a customer receives goes through GHL, so it lands in their
  -- conversation history and respects their DND settings.
  CHECK (audience <> 'customer' OR provider = 'ghl')
);
CREATE INDEX notifications_queue_idx ON notifications (scheduled_for) WHERE status = 'queued';
COMMENT ON TABLE notifications IS '[LEDGER] Messages the engine sends to staff and instructors (sign-in links, coverage and demand alerts), plus one-off customer messages it asks GHL to send (e.g. "no seat opened"). Confirmations and reminders are GHL workflows, not rows here.';


-- =============================================================================
-- 13. PUBLIC SITE CONTENT
-- =============================================================================

CREATE TABLE page_content (
  id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  scope                 text NOT NULL CHECK (scope IN ('global', 'state', 'metro', 'course', 'metro_course', 'site')),
  state_code            char(2),
  metro_id              bigint REFERENCES metros (id),
  course_family_id      smallint REFERENCES course_families (id),
  site_id               bigint REFERENCES sites (id),
  block_key             text NOT NULL,       -- 'intro', 'who_its_for', 'what_to_bring', 'faq', ...
  body_markdown         text NOT NULL,
  status                text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'approved')),
  approved_by_user_id  bigint REFERENCES user_accounts (id),
  approved_at           timestamptz,
  updated_at            timestamptz NOT NULL DEFAULT now(),
  UNIQUE NULLS NOT DISTINCT (scope, state_code, metro_id, course_family_id, site_id, block_key),
  CHECK (status <> 'approved' OR approved_by_user_id IS NOT NULL),
  CHECK (CASE scope
           WHEN 'global'       THEN num_nonnulls(state_code, metro_id, course_family_id, site_id) = 0
           WHEN 'state'        THEN state_code IS NOT NULL AND num_nonnulls(metro_id, course_family_id, site_id) = 0
           WHEN 'metro'        THEN metro_id IS NOT NULL AND num_nonnulls(state_code, course_family_id, site_id) = 0
           WHEN 'course'       THEN course_family_id IS NOT NULL AND num_nonnulls(state_code, metro_id, site_id) = 0
           WHEN 'metro_course' THEN num_nonnulls(metro_id, course_family_id) = 2 AND num_nonnulls(state_code, site_id) = 0
           WHEN 'site'         THEN site_id IS NOT NULL AND num_nonnulls(state_code, metro_id, course_family_id) = 0
         END)
);
COMMENT ON TABLE page_content IS '[OWNED] Unique copy per metro + course page, location notes and FAQs, approved by Bre. Lets wording change without a deploy.';

CREATE TABLE url_redirects (
  from_path     text PRIMARY KEY CHECK (from_path ~ '^/'),
  to_path       text NOT NULL CHECK (to_path ~ '^/'),
  status_code   smallint NOT NULL DEFAULT 301 CHECK (status_code IN (301, 302, 410)),
  reason        text NOT NULL CHECK (reason IN ('slug_changed', 'class_rescheduled', 'site_renamed', 'manual')),
  session_id    bigint REFERENCES sessions (id),
  created_at    timestamptz NOT NULL DEFAULT now(),
  CHECK (from_path <> to_path)
);
COMMENT ON TABLE url_redirects IS '[OWNED] Old URLs that must keep working after a slug or date change. Past-class redirects to the metro + course page are computed from the session, not stored.';


-- =============================================================================
-- 14. AUDIT LOG (append-only)
-- =============================================================================

CREATE TABLE audit_log (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  occurred_at     timestamptz NOT NULL DEFAULT now(),
  actor_type      text NOT NULL CHECK (actor_type IN ('user', 'customer', 'system', 'webhook')),
  user_account_id bigint REFERENCES user_accounts (id),
  acting_role     text REFERENCES roles (code),   -- the role/dashboard the action was taken from
  action          text NOT NULL,       -- 'registration.transfer', 'refund.approve', 'session.capacity_override', ...
  entity_type     text NOT NULL,
  entity_id       bigint,
  reason          text,
  before          jsonb,
  after           jsonb,
  request_id      uuid,
  ip              inet,
  CHECK ((actor_type = 'user') = (user_account_id IS NOT NULL))
);
CREATE INDEX audit_log_entity_idx ON audit_log (entity_type, entity_id, occurred_at);
CREATE INDEX audit_log_user_idx ON audit_log (user_account_id, occurred_at);
COMMENT ON TABLE audit_log IS '[OWNED] Every CS, ops and instructor action. Rows can never be changed or deleted.';

CREATE FUNCTION audit_log_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'audit_log is append-only' USING ERRCODE = 'insufficient_privilege';
END $$;
CREATE TRIGGER audit_log_no_update BEFORE UPDATE OR DELETE ON audit_log
  FOR EACH ROW EXECUTE FUNCTION audit_log_immutable();
CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON audit_log
  FOR EACH STATEMENT EXECUTE FUNCTION audit_log_immutable();


-- =============================================================================
-- 15. SEAT ACCOUNTING AND THE CAPACITY GUARANTEE
-- =============================================================================
-- The app books a seat like this, in one transaction:
--   SELECT ... FROM sessions WHERE id = $1 FOR NO KEY UPDATE;   -- serialise buyers
--   check session_seats_available($1) >= qty;
--   INSERT seat_holds ...; INSERT registrations (status 'pending') ...;
--   COMMIT;  then create the Stripe Checkout session.
-- The constraint triggers below are the safety net: whatever code path writes
-- holds, registrations, overrides or capacity, the commit fails if the class
-- would be oversold. They are DEFERRED so a hold can be converted into
-- confirmed registrations within one transaction in any order.

CREATE FUNCTION session_seats_used(p_session_id bigint) RETURNS integer
LANGUAGE sql STABLE AS $$
  SELECT
      COALESCE((SELECT sum(h.quantity) FROM seat_holds h
                 WHERE h.session_id = p_session_id AND h.status = 'active' AND h.expires_at > now()), 0)::integer
    + (SELECT count(*) FROM registrations r
        WHERE r.session_id = p_session_id AND is_seat_consuming(r.status))::integer
    + COALESCE((SELECT sum(x.seats) FROM external_seat_reservations x
                 WHERE x.session_id = p_session_id), 0)::integer
$$;

CREATE FUNCTION session_seat_limit(p_session_id bigint) RETURNS integer
LANGUAGE sql STABLE AS $$
  SELECT s.capacity + COALESCE((SELECT sum(o.seats) FROM seat_overrides o
                                 WHERE o.session_id = s.id AND o.revoked_at IS NULL), 0)::integer
  FROM sessions s WHERE s.id = p_session_id
$$;

CREATE FUNCTION session_seats_available(p_session_id bigint) RETURNS integer
LANGUAGE sql STABLE AS $$
  SELECT session_seat_limit(p_session_id) - session_seats_used(p_session_id)
$$;

CREATE FUNCTION assert_session_capacity(p_session_id bigint) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
  v_limit integer;
  v_used  integer;
BEGIN
  -- Lock the class row so concurrent bookings are checked one at a time.
  -- NO KEY UPDATE (not UPDATE): it does not conflict with the KEY SHARE locks
  -- that every foreign-key insert into seat_holds/registrations takes on this
  -- row, so buyers queue instead of deadlocking.
  PERFORM 1 FROM sessions WHERE id = p_session_id FOR NO KEY UPDATE;
  v_limit := session_seat_limit(p_session_id);
  v_used  := session_seats_used(p_session_id);
  IF v_used > v_limit THEN
    RAISE EXCEPTION 'session % is full: % seats used, limit %', p_session_id, v_used, v_limit
      USING ERRCODE = 'check_violation', HINT = 'nbc_session_full';
  END IF;
END $$;

CREATE FUNCTION trg_capacity_from_session_id() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM assert_session_capacity(NEW.session_id);
  RETURN NULL;
END $$;

CREATE FUNCTION trg_capacity_from_sessions() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM assert_session_capacity(NEW.id);
  RETURN NULL;
END $$;

-- Holds: new, reactivated, enlarged, extended or moved.
CREATE CONSTRAINT TRIGGER seat_holds_capacity
  AFTER INSERT OR UPDATE OF status, quantity, expires_at, session_id ON seat_holds
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW WHEN (NEW.status = 'active')
  EXECUTE FUNCTION trg_capacity_from_session_id();

-- Registrations that start consuming a seat, or move to another class.
-- (confirmed → completed does not re-check.)
CREATE CONSTRAINT TRIGGER registrations_capacity_ins
  AFTER INSERT ON registrations
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW WHEN (is_seat_consuming(NEW.status))
  EXECUTE FUNCTION trg_capacity_from_session_id();
CREATE CONSTRAINT TRIGGER registrations_capacity_upd
  AFTER UPDATE OF status, session_id ON registrations
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW WHEN (is_seat_consuming(NEW.status)
                     AND (NOT is_seat_consuming(OLD.status) OR OLD.session_id IS DISTINCT FROM NEW.session_id))
  EXECUTE FUNCTION trg_capacity_from_session_id();

-- Revoking an override can't strand sold seats.
CREATE CONSTRAINT TRIGGER seat_overrides_capacity
  AFTER UPDATE OF revoked_at, seats ON seat_overrides
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW EXECUTE FUNCTION trg_capacity_from_session_id();

-- Lowering a class max (co-instructor removed, Airtable seat change) can't
-- drop below seats already sold.
CREATE CONSTRAINT TRIGGER sessions_capacity
  AFTER UPDATE OF capacity ON sessions
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW WHEN (NEW.capacity < OLD.capacity)
  EXECUTE FUNCTION trg_capacity_from_sessions();

-- Seats can only be sold in a live class of a metro that has cut over to the
-- engine. "Status includes Enrollware" is set in every metro, so is_published
-- alone is not enough: the metro must be on the engine too (never both).
CREATE FUNCTION trg_hold_requires_live_session() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE s record;
BEGIN
  SELECT se.status, se.is_published, se.starts_at, se.sales_close_at, m.booking_system
    INTO s
    FROM sessions se JOIN metros m ON m.id = se.metro_id
   WHERE se.id = NEW.session_id;
  IF s.status <> 'scheduled' OR s.booking_system <> 'engine' OR s.starts_at <= now() THEN
    RAISE EXCEPTION 'session % is not open for booking (status %, metro on %)',
      NEW.session_id, s.status, s.booking_system USING ERRCODE = 'check_violation';
  END IF;
  -- Public and phone sales also need the publish flag; website checkouts also need an open sales window (0037).
  -- (Waitlist offers run to the waitlist cut-off; invoice registrations skip holds.)
  IF TG_TABLE_NAME = 'seat_holds' THEN
    IF (NEW.kind IN ('checkout', 'phone_link') AND NOT s.is_published)
       OR (NEW.kind = 'checkout' AND s.sales_close_at IS NOT NULL AND now() >= s.sales_close_at) THEN
      RAISE EXCEPTION 'session % is not on sale', NEW.session_id USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER seat_holds_live_session BEFORE INSERT ON seat_holds
  FOR EACH ROW EXECUTE FUNCTION trg_hold_requires_live_session();
-- Invoice registrations and transfers bypass holds, so check them directly.
CREATE TRIGGER registrations_live_session BEFORE INSERT OR UPDATE OF session_id ON registrations
  FOR EACH ROW WHEN (NEW.status IN ('pending', 'awaiting_payment', 'confirmed'))
  EXECUTE FUNCTION trg_hold_requires_live_session();

-- 0037: online booking closes before class (checkout_online_close_hours since 0039); phone bookings until the class starts.
CREATE FUNCTION online_sales_close(p_starts timestamptz, p_tz text) RETURNS timestamptz
LANGUAGE sql STABLE AS $$
  SELECT CASE WHEN h.hours <= 0 THEN NULL ELSE p_starts - make_interval(hours => h.hours) END
    FROM (SELECT coalesce((SELECT CASE WHEN jsonb_typeof(value) = 'number' THEN (value #>> '{}')::int END
                             FROM app_settings WHERE key = 'checkout_online_close_hours'), 5) AS hours) h
$$;
COMMENT ON FUNCTION online_sales_close(timestamptz, text) IS 'When online booking closes for a class starting at p_starts (checkout_online_close_hours before it; NULL = until it starts) (0037, hours since 0039).';

CREATE FUNCTION trg_session_sales_close() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  NEW.sales_close_at := online_sales_close(NEW.starts_at, NEW.time_zone);
  RETURN NEW;
END $$;
CREATE TRIGGER sessions_sales_close BEFORE INSERT OR UPDATE OF starts_at, time_zone, sales_close_at ON sessions
  FOR EACH ROW EXECUTE FUNCTION trg_session_sales_close();

-- Changing the setting moves every class that hasn't started.
CREATE FUNCTION trg_online_close_setting() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.key = 'checkout_online_close_hours' AND NEW.value IS DISTINCT FROM OLD.value THEN
    UPDATE sessions SET sales_close_at = NULL WHERE starts_at > now();     -- the sessions trigger recomputes it
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER app_settings_online_close AFTER UPDATE OF value ON app_settings
  FOR EACH ROW EXECUTE FUNCTION trg_online_close_setting();


-- One email, one seat in a course per 18 months (decided Nov 6): Red Cross
-- certifies by email, so a second person booked on the same email for the
-- same course can't be certified. Different courses on one email are fine;
-- after 18 months the student can book again to renew. Seats that count:
-- booked, invoiced, completed, waiting for a transfer, or in a live hold.
CREATE FUNCTION trg_same_course_block() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v_months integer; v_family smallint; v_starts timestamptz; v_clash timestamptz; v_course text;
BEGIN
  SELECT (value #>> '{}')::integer INTO v_months FROM app_settings WHERE key = 'same_course_block_months';
  IF COALESCE(v_months, 0) <= 0 THEN
    RETURN NEW;
  END IF;
  SELECT s.course_family_id, s.starts_at, cf.name INTO v_family, v_starts, v_course
    FROM sessions s JOIN course_families cf ON cf.id = s.course_family_id WHERE s.id = NEW.session_id;
  SELECT s.starts_at INTO v_clash
    FROM registrations r JOIN sessions s ON s.id = r.session_id
   WHERE r.attendee_email = NEW.attendee_email AND r.id <> NEW.id AND r.order_id <> NEW.order_id
     AND s.course_family_id = v_family
     AND s.starts_at > v_starts - make_interval(months => v_months)
     AND s.starts_at < v_starts + make_interval(months => v_months)
     AND (r.status IN ('awaiting_payment', 'confirmed', 'completed', 'displaced')
          OR (r.status = 'pending' AND EXISTS (SELECT 1 FROM seat_holds h WHERE h.id = r.seat_hold_id
                                                 AND h.status = 'active' AND h.expires_at > now())))
   ORDER BY s.starts_at LIMIT 1;
  IF FOUND THEN
    RAISE EXCEPTION 'same course within % months: % already has % on %', v_months, NEW.attendee_email, v_course,
      to_char(v_clash, 'YYYY-MM-DD') USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER registrations_same_course BEFORE INSERT OR UPDATE OF status, session_id, attendee_email
  ON registrations FOR EACH ROW WHEN (NEW.status IN ('pending', 'awaiting_payment', 'confirmed'))
  EXECUTE FUNCTION trg_same_course_block();

-- 0023: the same-course rule (one email, one seat in a course per same_course_block_months), checked when joining a waiting list
-- for everyone in the group.
CREATE FUNCTION trg_waitlist_person_same_course() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v_months integer; v_family smallint; v_starts timestamptz; v_clash timestamptz; v_course text;
BEGIN
  SELECT (value #>> '{}')::integer INTO v_months FROM app_settings WHERE key = 'same_course_block_months';
  IF COALESCE(v_months, 0) <= 0 THEN
    RETURN NEW;
  END IF;
  SELECT s.course_family_id, s.starts_at, cf.name INTO v_family, v_starts, v_course
    FROM waitlist_entries w JOIN sessions s ON s.id = w.session_id JOIN course_families cf ON cf.id = s.course_family_id
   WHERE w.id = NEW.waitlist_entry_id;
  SELECT s.starts_at INTO v_clash
    FROM registrations r JOIN sessions s ON s.id = r.session_id
   WHERE r.attendee_email = NEW.email AND s.course_family_id = v_family
     AND s.starts_at > v_starts - make_interval(months => v_months)
     AND s.starts_at < v_starts + make_interval(months => v_months)
     AND (r.status IN ('awaiting_payment', 'confirmed', 'completed', 'displaced')
          OR (r.status = 'pending' AND EXISTS (SELECT 1 FROM seat_holds h WHERE h.id = r.seat_hold_id
                                                 AND h.status = 'active' AND h.expires_at > now())))
   ORDER BY s.starts_at LIMIT 1;
  IF FOUND THEN
    RAISE EXCEPTION 'same course within % months: % already has % on %', v_months, NEW.email, v_course,
      to_char(v_clash, 'YYYY-MM-DD') USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER waitlist_entry_people_same_course BEFORE INSERT OR UPDATE OF email ON waitlist_entry_people
  FOR EACH ROW EXECUTE FUNCTION trg_waitlist_person_same_course();


-- Waitlist size: people waiting (by party size) may not exceed the session's
-- list limit, which the engine sets from the location type (rules doc §3).
CREATE FUNCTION trg_waitlist_limit() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v_limit integer; v_waiting integer;
BEGIN
  SELECT waitlist_limit INTO v_limit FROM sessions WHERE id = NEW.session_id FOR NO KEY UPDATE;
  SELECT COALESCE(sum(party_size), 0) INTO v_waiting FROM waitlist_entries
   WHERE session_id = NEW.session_id AND status IN ('card_pending', 'waiting', 'offered');
  IF v_waiting > v_limit THEN
    RAISE EXCEPTION 'waitlist for session % is full (% waiting, limit %)', NEW.session_id, v_waiting, v_limit
      USING ERRCODE = 'check_violation', HINT = 'nbc_waitlist_full';
  END IF;
  RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER waitlist_entries_limit
  AFTER INSERT OR UPDATE OF status, party_size, session_id ON waitlist_entries
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW WHEN (NEW.status IN ('card_pending', 'waiting', 'offered'))
  EXECUTE FUNCTION trg_waitlist_limit();

-- Waiting-list size and location type come from the room (hub 9c, 9d; 0009):
-- a room that holds more than one instructor's max is a co-instructor
-- location, listing the room space above that max up to one instructor's
-- worth; a one-instructor location has no waiting list (0023: no list where a
-- co-instructor isn't possible).
CREATE FUNCTION trg_session_waitlist_rules() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.room_max_student_count > NEW.one_instructor_max THEN
    NEW.location_type := 'co_instructor';
    NEW.waitlist_limit := LEAST(NEW.room_max_student_count - NEW.one_instructor_max, NEW.one_instructor_max);
  ELSE
    NEW.location_type := 'one_instructor';
    NEW.capacity_basis := 'one_instructor';
    NEW.waitlist_limit := 0;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER sessions_waitlist_rules BEFORE INSERT OR UPDATE OF one_instructor_max, room_max_student_count
  ON sessions FOR EACH ROW EXECUTE FUNCTION trg_session_waitlist_rules();

-- A room only hosts the course families it is equipped for (when listed).
CREATE FUNCTION trg_room_hosts_family() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF EXISTS (SELECT 1 FROM room_course_families WHERE room_id = NEW.room_id)
     AND NOT EXISTS (SELECT 1 FROM room_course_families
                      WHERE room_id = NEW.room_id AND course_family_id = NEW.course_family_id) THEN
    RAISE EXCEPTION 'room % is not set up for course family %', NEW.room_id, NEW.course_family_id
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER sessions_room_hosts_family BEFORE INSERT OR UPDATE OF room_id, course_family_id ON sessions
  FOR EACH ROW EXECUTE FUNCTION trg_room_hosts_family();

-- The two money-and-seat decisions the plan reserves for managers are also
-- checked in the database: extra seats over the limit, and large refunds.
CREATE FUNCTION trg_require_permission() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v_user bigint; v_perm text; v_metro bigint;
BEGIN
  v_perm := TG_ARGV[0];
  v_user := NEW.approved_by_user_id;
  IF TG_TABLE_NAME = 'seat_overrides' THEN
    SELECT metro_id INTO v_metro FROM sessions WHERE id = NEW.session_id;
  ELSE
    SELECT se.metro_id INTO v_metro
      FROM registrations r JOIN sessions se ON se.id = r.session_id WHERE r.id = NEW.registration_id;
  END IF;
  IF v_user IS NOT NULL AND NOT user_has_permission(v_user, v_perm, v_metro) THEN
    RAISE EXCEPTION 'user % lacks permission %', v_user, v_perm USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER seat_overrides_permission BEFORE INSERT OR UPDATE OF approved_by_user_id ON seat_overrides
  FOR EACH ROW EXECUTE FUNCTION trg_require_permission('class.capacity_override');
CREATE TRIGGER refunds_permission BEFORE INSERT OR UPDATE OF approved_by_user_id ON refunds
  FOR EACH ROW WHEN (NEW.requires_manager_approval)
  EXECUTE FUNCTION trg_require_permission('refund.approve_large');

-- Co-instructors only at co-instructor locations.
CREATE FUNCTION trg_co_instructor_room_check() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE s sessions%ROWTYPE;
BEGIN
  SELECT * INTO s FROM sessions WHERE id = NEW.session_id;
  IF s.location_type <> 'co_instructor' OR s.room_max_student_count <= s.one_instructor_max THEN
    RAISE EXCEPTION 'session % is at a one-instructor location (room max %, one-instructor max %)',
      s.id, s.room_max_student_count, s.one_instructor_max USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER assignments_co_room BEFORE INSERT OR UPDATE OF role, status ON assignments
  FOR EACH ROW WHEN (NEW.role = 'co' AND NEW.status = 'assigned')
  EXECUTE FUNCTION trg_co_instructor_room_check();

-- 0021: certified helpers. Who may be a certified helper on a class (the database decides; the Ops Hub and the API only ask).
CREATE FUNCTION trg_certified_helper_rules() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  s sessions%ROWTYPE;
  i instructors%ROWTYPE;
  family text;
  types text[];
  most integer;
  others integer;
BEGIN
  SELECT * INTO s FROM sessions WHERE id = NEW.session_id;
  SELECT code INTO family FROM course_families WHERE id = s.course_family_id;
  IF family IS DISTINCT FROM 'IT' THEN
    RAISE EXCEPTION 'A certified helper is only for Instructor Training classes.' USING ERRCODE = 'check_violation';
  END IF;
  IF (TG_OP = 'INSERT' OR OLD.status <> 'assigned') AND (s.status <> 'scheduled' OR s.starts_at <= now()) THEN
    RAISE EXCEPTION 'This class has started or is no longer on.' USING ERRCODE = 'check_violation';
  END IF;
  SELECT * INTO i FROM instructors WHERE id = NEW.instructor_id;
  IF i.status = 'suspended' OR i.source_deleted_at IS NOT NULL OR coalesce(i.removal_status, '') = 'Removed' THEN
    RAISE EXCEPTION 'This person''s instructor record is suspended or removed.' USING ERRCODE = 'check_violation';
  END IF;
  SELECT coalesce(array_agg(t), '{}') INTO types
    FROM app_settings, jsonb_array_elements_text(value) AS t WHERE key = 'certified_helper_cert_types';
  IF NOT EXISTS (SELECT 1 FROM instructor_certs c
                  WHERE c.instructor_id = i.id AND c.cert_type = ANY (types) AND c.expires_on >= s.local_date) THEN
    RAISE EXCEPTION 'A certified helper needs a certification (Adult CPR/AED or higher) that is current on the class date.'
      USING ERRCODE = 'check_violation';
  END IF;
  IF EXISTS (SELECT 1 FROM time_off t WHERE t.instructor_id = i.id AND t.during && s.time_range) THEN
    RAISE EXCEPTION 'This person is away (time off) at that time.' USING ERRCODE = 'check_violation';
  END IF;
  SELECT coalesce((SELECT (value #>> '{}')::integer FROM app_settings WHERE key = 'certified_helper_max'), 2) INTO most;
  SELECT count(*) INTO others FROM assignments
   WHERE session_id = NEW.session_id AND role = 'certified_helper' AND status = 'assigned' AND id IS DISTINCT FROM NEW.id;
  IF others >= most THEN
    RAISE EXCEPTION 'This class already has % certified helper(s), the most it can have.', others
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.source = 'console' AND NOT user_has_permission(NEW.awarded_by_user_id, 'teaching.helper_assign', s.metro_id) THEN
    RAISE EXCEPTION 'You can''t add certified helpers to classes in this city.' USING ERRCODE = 'insufficient_privilege';
  END IF;
  NEW.rate_cents := coalesce(NEW.rate_cents,
                             (SELECT (value #>> '{}')::integer FROM app_settings WHERE key = 'certified_helper_pay_cents'));
  RETURN NEW;
END $$;
CREATE TRIGGER assignments_certified_helper_rules BEFORE INSERT OR UPDATE OF role, status, session_id, instructor_id
  ON assignments FOR EACH ROW WHEN (NEW.role = 'certified_helper' AND NEW.status = 'assigned')
  EXECUTE FUNCTION trg_certified_helper_rules();


-- Keep assignment time ranges in step with the class (clash checks stay true
-- after a reschedule; a reschedule that creates a clash fails and is flagged).
CREATE FUNCTION trg_assignment_range_default() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  SELECT time_range INTO NEW.session_range FROM sessions WHERE id = NEW.session_id;
  RETURN NEW;
END $$;
CREATE TRIGGER assignments_range BEFORE INSERT OR UPDATE OF session_id ON assignments
  FOR EACH ROW EXECUTE FUNCTION trg_assignment_range_default();

CREATE FUNCTION trg_session_time_to_assignments() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE assignments SET session_range = NEW.time_range WHERE session_id = NEW.id;
  RETURN NULL;
END $$;
CREATE TRIGGER sessions_time_to_assignments AFTER UPDATE OF starts_at, ends_at ON sessions
  FOR EACH ROW EXECUTE FUNCTION trg_session_time_to_assignments();

-- 0013: instructor bids --------------------------------------------------------------------------------------
-- Who may request a class, and who may still be chosen for it (0021: not someone already chosen for another class
-- at the same time) ------------------------------------------------
-- NULL = allowed; otherwise the reason, in the words the instructor sees. p_for_choice: checking a request NBC
-- is about to choose (the offer may already be 'chosen', and the HUB first-dibs window no longer matters).
CREATE FUNCTION bid_block_reason(p_instructor_id bigint, p_offer_id bigint, p_for_choice boolean DEFAULT false)
RETURNS text LANGUAGE plpgsql STABLE AS $$
DECLARE
  o class_offers%ROWTYPE;
  s sessions%ROWTYPE;
  i instructors%ROWTYPE;
BEGIN
  SELECT * INTO o FROM class_offers WHERE id = p_offer_id;
  IF NOT FOUND OR o.status NOT IN ('open', 'chosen') OR (NOT p_for_choice AND o.status <> 'open') THEN
    RETURN 'This class is no longer open for requests.';
  END IF;
  SELECT * INTO s FROM sessions WHERE id = o.session_id;
  IF s.status <> 'scheduled' OR s.starts_at <= now() THEN
    RETURN 'This class has started or is no longer on.';
  END IF;
  SELECT * INTO i FROM instructors WHERE id = p_instructor_id;
  IF NOT FOUND OR i.status <> 'active' OR i.source_deleted_at IS NOT NULL
     OR coalesce(i.removal_status, '') = 'Removed' THEN
    RETURN 'Your instructor record isn''t active.';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM instructor_certs c
                   JOIN cert_type_course_families ct ON ct.cert_type = c.cert_type
                  WHERE c.instructor_id = i.id AND ct.course_family_id = s.course_family_id
                    AND c.expires_on >= s.local_date) THEN
    RETURN 'You need an instructor certification for this course that is current on the class date.';
  END IF;
  IF NOT (i.home_metro_id IS NOT DISTINCT FROM s.metro_id OR i.hub_metro_id IS NOT DISTINCT FROM s.metro_id
          OR EXISTS (SELECT 1 FROM instructor_metros m WHERE m.instructor_id = i.id AND m.metro_id = s.metro_id)) THEN
    RETURN 'This class is outside the cities you teach in.';
  END IF;
  IF NOT p_for_choice AND o.priority_until > now() AND i.hub_metro_id IS DISTINCT FROM s.metro_id THEN
    RETURN 'For now this class is open to this city''s HUB instructors only (until '
           || to_char(o.priority_until AT TIME ZONE s.time_zone, 'FMMon FMDD') || ').';
  END IF;
  IF EXISTS (SELECT 1 FROM assignments a
              WHERE a.session_id = s.id AND a.instructor_id = i.id AND a.status = 'assigned') THEN
    RETURN 'You already teach this class.';
  END IF;
  IF EXISTS (SELECT 1 FROM assignments a
              WHERE a.instructor_id = i.id AND a.status = 'assigned' AND a.session_range && s.time_range) THEN
    RETURN 'You already teach another class at that time.';
  END IF;
  IF p_for_choice AND EXISTS (SELECT 1 FROM class_offers o2
                                JOIN class_offer_requests r2 ON r2.id = o2.chosen_request_id
                                JOIN sessions s2 ON s2.id = o2.session_id
                               WHERE o2.id <> o.id AND o2.status = 'chosen' AND r2.instructor_id = i.id
                                 AND s2.status = 'scheduled' AND s2.time_range && s.time_range) THEN
    RETURN 'Already chosen for another class at that time (waiting for Airtable).';
  END IF;
  IF EXISTS (SELECT 1 FROM time_off t WHERE t.instructor_id = i.id AND t.during && s.time_range) THEN
    RETURN 'You''re away (time off) at that time.';
  END IF;
  RETURN NULL;
END $$;

-- A request is made (or made again after withdrawing) only when the instructor may request the class.
CREATE FUNCTION trg_bid_request_rules() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE why text;
BEGIN
  IF TG_OP = 'INSERT' AND NEW.status <> 'pending' THEN
    RAISE EXCEPTION 'A new request starts as pending.' USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.status = 'pending' AND (TG_OP = 'INSERT' OR OLD.status = 'withdrawn') THEN
    why := bid_block_reason(NEW.instructor_id, NEW.class_offer_id, false);
    IF why IS NOT NULL THEN
      RAISE EXCEPTION '%', why USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER class_offer_requests_rules BEFORE INSERT OR UPDATE OF status ON class_offer_requests
  FOR EACH ROW EXECUTE FUNCTION trg_bid_request_rules();

-- Choosing: the request belongs to this offer and is still live, the instructor still qualifies, and the
-- person choosing may approve who teaches (lead) or add helper instructors (co) in the class's city.
CREATE FUNCTION trg_bid_choice_rules() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  r class_offer_requests%ROWTYPE;
  metro bigint;
  why text;
BEGIN
  SELECT * INTO r FROM class_offer_requests WHERE id = NEW.chosen_request_id;
  IF NOT FOUND OR r.class_offer_id <> NEW.id OR r.status NOT IN ('pending', 'chosen') THEN
    RAISE EXCEPTION 'That request isn''t a live request for this class.' USING ERRCODE = 'check_violation';
  END IF;
  why := bid_block_reason(r.instructor_id, NEW.id, true);
  IF why IS NOT NULL THEN
    RAISE EXCEPTION 'This instructor can''t be chosen: %', why USING ERRCODE = 'check_violation';
  END IF;
  SELECT metro_id INTO metro FROM sessions WHERE id = NEW.session_id;
  IF NOT user_has_permission(NEW.chosen_by_user_id,
                             CASE NEW.role WHEN 'lead' THEN 'teaching.award' ELSE 'teaching.helper_assign' END,
                             metro) THEN
    RAISE EXCEPTION 'You can''t choose who teaches classes in this city.' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER class_offers_choice_rules BEFORE UPDATE ON class_offers
  FOR EACH ROW WHEN (NEW.status = 'chosen' AND (OLD.status <> 'chosen' OR NEW.chosen_request_id IS DISTINCT FROM OLD.chosen_request_id))
  EXECUTE FUNCTION trg_bid_choice_rules();

-- When an instructor is assigned to a class with an open or chosen offer for that role: if they requested it,
-- their request is awarded and linked to the assignment (the others are declined); if they didn't, the offer
-- closes (someone else got the class, e.g. named in Airtable).
CREATE FUNCTION trg_assignment_settles_offer() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  o class_offers%ROWTYPE;
  r class_offer_requests%ROWTYPE;
BEGIN
  SELECT * INTO o FROM class_offers
   WHERE session_id = NEW.session_id AND role = NEW.role AND status IN ('open', 'chosen') FOR NO KEY UPDATE;
  IF NOT FOUND THEN
    RETURN NEW;
  END IF;
  SELECT * INTO r FROM class_offer_requests
   WHERE class_offer_id = o.id AND instructor_id = NEW.instructor_id AND status IN ('pending', 'chosen');
  IF FOUND THEN
    NEW.class_offer_request_id := coalesce(NEW.class_offer_request_id, r.id);
    UPDATE class_offer_requests SET status = 'awarded', decided_at = now() WHERE id = r.id;
    UPDATE class_offer_requests SET status = 'declined', decided_at = now()
     WHERE class_offer_id = o.id AND id <> r.id AND status IN ('pending', 'chosen');
    UPDATE class_offers SET status = 'awarded', chosen_request_id = r.id, chosen_at = coalesce(chosen_at, now()),
                            closed_at = now(),
                            closed_reason = CASE WHEN o.chosen_request_id = r.id THEN 'Awarded to the chosen instructor.'
                                                 ELSE 'Awarded: the instructor who requested it was assigned.' END
     WHERE id = o.id;
  ELSE
    UPDATE class_offer_requests SET status = 'closed', decided_at = now()
     WHERE class_offer_id = o.id AND status IN ('pending', 'chosen');
    UPDATE class_offers SET status = 'cancelled', closed_at = now(),
                            closed_reason = 'Another instructor was assigned.'
     WHERE id = o.id;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER assignments_settle_offer BEFORE INSERT ON assignments
  FOR EACH ROW WHEN (NEW.status = 'assigned')
  EXECUTE FUNCTION trg_assignment_settles_offer();

-- A cancelled class frees its instructors' time.
CREATE FUNCTION trg_session_cancel_releases_instructors() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE assignments
     SET status = 'removed', released_at = now(), released_by = 'ops', release_reason = 'class_cancelled'
   WHERE session_id = NEW.id AND status = 'assigned';
  RETURN NULL;
END $$;
CREATE TRIGGER sessions_cancel_releases_instructors AFTER UPDATE OF status ON sessions
  FOR EACH ROW WHEN (NEW.status = 'cancelled' AND OLD.status <> 'cancelled')
  EXECUTE FUNCTION trg_session_cancel_releases_instructors();


-- Buying a seat makes an account holder a student. When a registration is
-- confirmed, the account with the attendee's (or buyer's) email gets the
-- 'student' role if it doesn't have it yet. Guests without an account are
-- untouched; they become students the moment they create one (the sign-up
-- code calls grant_student_role_if_booked).
CREATE FUNCTION grant_student_role_if_booked(p_user_id bigint) RETURNS boolean
LANGUAGE plpgsql AS $$
DECLARE v_email citext;
BEGIN
  SELECT email INTO v_email FROM user_accounts WHERE id = p_user_id;
  IF NOT EXISTS (SELECT 1 FROM registrations r JOIN orders o ON o.id = r.order_id
                  WHERE r.status IN ('awaiting_payment', 'confirmed', 'completed', 'no_show')
                    AND (r.attendee_email = v_email OR o.buyer_email = v_email)) THEN
    RETURN false;
  END IF;
  INSERT INTO user_roles (user_account_id, role_code)
  SELECT p_user_id, 'student'
  WHERE NOT EXISTS (SELECT 1 FROM user_roles WHERE user_account_id = p_user_id
                       AND role_code = 'student' AND revoked_at IS NULL);
  RETURN true;
END $$;

CREATE FUNCTION trg_registration_grants_student() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  INSERT INTO user_roles (user_account_id, role_code)
  SELECT a.id, 'student'
    FROM user_accounts a
   WHERE (a.email IN (NEW.attendee_email, (SELECT buyer_email FROM orders WHERE id = NEW.order_id))
          OR a.id = (SELECT buyer_user_id FROM orders WHERE id = NEW.order_id))
     AND NOT EXISTS (SELECT 1 FROM user_roles ur WHERE ur.user_account_id = a.id
                        AND ur.role_code = 'student' AND ur.revoked_at IS NULL);
  RETURN NULL;
END $$;
CREATE TRIGGER registrations_grant_student
  AFTER INSERT OR UPDATE OF status ON registrations
  FOR EACH ROW WHEN (NEW.status IN ('awaiting_payment', 'confirmed'))
  EXECUTE FUNCTION trg_registration_grants_student();


-- =============================================================================
-- 16. VIEWS
-- =============================================================================

-- Live seat numbers for class pages, console and instructor portal.
CREATE VIEW session_availability AS
SELECT
  s.id                                   AS session_id,
  s.capacity,
  COALESCE(ov.seats, 0)                  AS override_seats,
  s.capacity + COALESCE(ov.seats, 0)     AS seat_limit,
  COALESCE(ex.seats, 0)                  AS external_seats,
  COALESCE(h.seats, 0)                   AS held_seats,
  COALESCE(r.sold, 0)                    AS sold_seats,
  s.capacity + COALESCE(ov.seats, 0)
    - COALESCE(ex.seats, 0) - COALESCE(h.seats, 0) - COALESCE(r.sold, 0) AS seats_left,
  COALESCE(w.waiting, 0)                 AS waitlist_count,
  s.waitlist_limit,
  s.location_type
FROM sessions s
LEFT JOIN LATERAL (SELECT sum(seats)::int AS seats FROM seat_overrides
                    WHERE session_id = s.id AND revoked_at IS NULL) ov ON true
LEFT JOIN LATERAL (SELECT sum(seats)::int AS seats FROM external_seat_reservations
                    WHERE session_id = s.id) ex ON true
LEFT JOIN LATERAL (SELECT sum(quantity)::int AS seats FROM seat_holds
                    WHERE session_id = s.id AND status = 'active' AND expires_at > now()) h ON true
LEFT JOIN LATERAL (SELECT count(*)::int AS sold FROM registrations
                    WHERE session_id = s.id AND is_seat_consuming(status)) r ON true
LEFT JOIN LATERAL (SELECT sum(party_size)::int AS waiting FROM waitlist_entries
                    WHERE session_id = s.id AND status IN ('waiting', 'offered')) w ON true;

-- Waitlist with positions (offer-expired and card-declined students keep a place but are skipped).
CREATE VIEW waitlist_queue AS
SELECT
  e.*,
  row_number() OVER (PARTITION BY e.session_id ORDER BY e.joined_at, e.id) AS position
FROM waitlist_entries e
WHERE e.status IN ('waiting', 'offered', 'offer_expired', 'card_declined');

-- Break-even per class: ceil(co-instructor pay / (class price − cert cost)).
-- Uses the class's lowest offered price (conservative when A&P and Adult
-- differ); see open question in docs/database-architecture.md.
CREATE VIEW session_break_even AS
SELECT
  sp.session_id,
  min(sp.price_cents) AS class_price_cents,
  CASE WHEN min(sp.price_cents) > max(cert.v)
       THEN ceil(max(pay.v)::numeric / (min(sp.price_cents) - max(cert.v)))::int END
    AS waitlist_needed_for_co_instructor
FROM session_products sp
LEFT JOIN LATERAL (SELECT (value #>> '{}')::int AS v FROM app_settings WHERE key = 'co_instructor_pay_cents') pay ON true
LEFT JOIN LATERAL (SELECT (value #>> '{}')::int AS v FROM app_settings WHERE key = 'cert_cost_cents_per_student') cert ON true
WHERE sp.is_offered
GROUP BY sp.session_id;

-- The console's "unsynced with GHL" list.
CREATE VIEW unsynced_items AS
SELECT j.id AS outbox_job_id, j.target, j.operation, j.entity_type, j.entity_id,
       j.status, j.attempts, j.last_error, j.created_at, j.run_after
FROM outbox_jobs j
WHERE j.status IN ('failed', 'dead')
   OR (j.status = 'pending' AND j.created_at < now() - interval '10 minutes');

-- Ops coverage board: published classes with no lead instructor yet.
CREATE VIEW sessions_needing_instructor AS
SELECT s.id AS session_id, s.metro_id, s.site_id, s.course_family_id, s.starts_at,
       (s.starts_at::date - now()::date) AS days_out,
       EXISTS (SELECT 1 FROM class_offers o
                WHERE o.session_id = s.id AND o.role = 'lead' AND o.status = 'open') AS offer_open
FROM sessions s
WHERE s.status = 'scheduled' AND s.is_published AND s.starts_at > now()
  AND NOT EXISTS (SELECT 1 FROM assignments a
                   WHERE a.session_id = s.id AND a.role = 'lead' AND a.status = 'assigned');


-- =============================================================================
-- 16b. SELF-SERVICE: CREDIT CODES AND THE TRANSFER RULES (0024)
-- =============================================================================
-- A booked seat can be turned into a credit code worth what it paid; anyone can use the code at checkout. No
-- transfer (self-service, or a customer's request to customer service) inside transfer_cutoff_hours of either class;
-- a student moves a seat themselves at most self_transfers_per_seat times.

-- Credit codes.
CREATE TABLE credit_codes (
  id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id               uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  code                    text NOT NULL UNIQUE CHECK (code ~ '^(NBC|SC)-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$'),
  amount_cents            integer NOT NULL CHECK (amount_cents > 0),
  balance_cents           integer NOT NULL CHECK (balance_cents >= 0),
  status                  text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'used', 'void')),
  source_registration_id  bigint UNIQUE REFERENCES registrations (id),
  issued_to_first_name    text NOT NULL,
  issued_to_email         citext NOT NULL,
  via                     text NOT NULL CHECK (via IN ('student', 'staff')),
  issued_by_user_id       bigint REFERENCES user_accounts (id),
  gift_email              citext,
  gift_sent_at            timestamptz,
  expires_at              timestamptz NOT NULL,
  last_reminded_at        timestamptz,
  livemode                boolean NOT NULL,
  void_reason             text,
  voided_at               timestamptz,
  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now(),
  CHECK (balance_cents <= amount_cents),
  CHECK (status <> 'used' OR balance_cents = 0),
  CHECK (status <> 'void' OR voided_at IS NOT NULL),
  CHECK (via <> 'staff' OR issued_by_user_id IS NOT NULL)
);
CREATE INDEX credit_codes_email_idx ON credit_codes (issued_to_email);
CREATE INDEX credit_codes_reminder_idx ON credit_codes (last_reminded_at) WHERE status = 'active';
COMMENT ON TABLE credit_codes IS '[OWNED] A booked seat turned into credit (0024): a code anyone can use at checkout, worth what the seat paid. The seat is cancelled with reason ''credit''; the money stays with NBC until the code is used.';

CREATE TABLE credit_redemptions (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  credit_code_id  bigint NOT NULL REFERENCES credit_codes (id),
  order_id        bigint NOT NULL UNIQUE REFERENCES orders (id),
  amount_cents    integer NOT NULL CHECK (amount_cents > 0),
  created_at      timestamptz NOT NULL DEFAULT now(),
  reversed_at     timestamptz
);
CREATE INDEX credit_redemptions_code_idx ON credit_redemptions (credit_code_id);
COMMENT ON TABLE credit_redemptions IS '[OWNED] A credit code used on an order (0024). Held when the seats are held; given back (reversed_at) when the order lapses or is cancelled unpaid.';

-- A credit is worth at most what its seat has left (paid, less refunds done or on their way), and the seat must have
-- been turned in for it.
CREATE FUNCTION trg_credit_issue() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE r record;
BEGIN
  IF NEW.source_registration_id IS NULL THEN
    RETURN NEW;
  END IF;
  SELECT rg.status, rg.cancel_reason_code, rg.amount_paid_cents - rg.amount_refunded_cents
           - (SELECT coalesce(sum(f.amount_cents), 0) FROM refunds f
               WHERE f.registration_id = rg.id AND f.status IN ('requested', 'approved', 'processing')) AS left_cents
    INTO r FROM registrations rg WHERE rg.id = NEW.source_registration_id;
  IF r.status IS DISTINCT FROM 'cancelled' OR r.cancel_reason_code IS DISTINCT FROM 'credit' THEN
    RAISE EXCEPTION 'credit needs its seat turned in (registration %)', NEW.source_registration_id
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.amount_cents > r.left_cents THEN
    RAISE EXCEPTION 'credit of % is more than the seat has left (%)', NEW.amount_cents, r.left_cents
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER credit_codes_issue BEFORE INSERT ON credit_codes FOR EACH ROW EXECUTE FUNCTION trg_credit_issue();

-- Using a code takes its amount off the balance; it must be active, unexpired and have enough left.
CREATE FUNCTION trg_credit_redeem() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE c record;
BEGIN
  SELECT id, status, balance_cents, expires_at INTO c FROM credit_codes WHERE id = NEW.credit_code_id FOR NO KEY UPDATE;
  IF c.status <> 'active' OR c.expires_at <= now() THEN
    RAISE EXCEPTION 'credit code % is not active', NEW.credit_code_id USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.amount_cents > c.balance_cents THEN
    RAISE EXCEPTION 'credit code % has % left, not %', NEW.credit_code_id, c.balance_cents, NEW.amount_cents
      USING ERRCODE = 'check_violation';
  END IF;
  UPDATE credit_codes SET balance_cents = balance_cents - NEW.amount_cents,
         status = CASE WHEN balance_cents - NEW.amount_cents = 0 THEN 'used' ELSE status END, updated_at = now()
   WHERE id = c.id;
  RETURN NEW;
END $$;
CREATE TRIGGER credit_redemptions_redeem BEFORE INSERT ON credit_redemptions
  FOR EACH ROW EXECUTE FUNCTION trg_credit_redeem();

-- Giving a held amount back.
CREATE FUNCTION trg_credit_reverse() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE credit_codes SET balance_cents = balance_cents + OLD.amount_cents,
         status = CASE WHEN status = 'used' THEN 'active' ELSE status END, updated_at = now()
   WHERE id = OLD.credit_code_id;
  RETURN NEW;
END $$;
CREATE TRIGGER credit_redemptions_reverse BEFORE UPDATE OF reversed_at ON credit_redemptions
  FOR EACH ROW WHEN (OLD.reversed_at IS NULL AND NEW.reversed_at IS NOT NULL)
  EXECUTE FUNCTION trg_credit_reverse();

-- An order that lapses or is cancelled before it's paid gives its credit back.
CREATE FUNCTION trg_order_releases_credit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE credit_redemptions SET reversed_at = now() WHERE order_id = NEW.id AND reversed_at IS NULL;
  RETURN NEW;
END $$;
CREATE TRIGGER orders_release_credit AFTER UPDATE OF status ON orders
  FOR EACH ROW WHEN (NEW.status IN ('expired', 'cancelled') AND OLD.status IN ('open', 'awaiting_payment'))
  EXECUTE FUNCTION trg_order_releases_credit();

-- The 24-hour rule and the self-service limit on transfers.
CREATE FUNCTION trg_transfer_rules() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v_hours integer; v_limit integer; v_to timestamptz; v_from timestamptz; v_used integer;
BEGIN
  IF NEW.via <> 'customer_link' AND NEW.reason <> 'customer_request' THEN
    RETURN NEW;                       -- NBC moved or cancelled the class, or a correction
  END IF;
  SELECT coalesce((value #>> '{}')::integer, 24) INTO v_hours FROM app_settings WHERE key = 'transfer_cutoff_hours';
  v_hours := coalesce(v_hours, 24);
  SELECT starts_at INTO v_to FROM sessions WHERE id = NEW.to_session_id;
  SELECT starts_at INTO v_from FROM sessions WHERE id = NEW.from_session_id;
  IF v_to <= now() THEN
    RETURN NEW;                       -- history: the seat's class already happened (imported or practice records)
  END IF;
  IF v_to < now() + make_interval(hours => v_hours) THEN
    RAISE EXCEPTION 'transfer inside % hours: the new class starts too soon', v_hours USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.reason = 'customer_request' AND v_from < now() + make_interval(hours => v_hours) THEN
    RAISE EXCEPTION 'transfer inside % hours: the booked class starts too soon', v_hours
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.via = 'customer_link' AND NEW.reason = 'customer_request' THEN
    SELECT coalesce((value #>> '{}')::integer, 1) INTO v_limit FROM app_settings WHERE key = 'self_transfers_per_seat';
    SELECT count(*) INTO v_used FROM registration_transfers
     WHERE registration_id = NEW.registration_id AND via = 'customer_link' AND reason = 'customer_request';
    IF v_used >= coalesce(v_limit, 1) THEN
      RAISE EXCEPTION 'self-service transfers used up for registration %', NEW.registration_id
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER registration_transfers_rules BEFORE INSERT ON registration_transfers
  FOR EACH ROW EXECUTE FUNCTION trg_transfer_rules();


-- =============================================================================
-- 16c. TEAM ALERTS AND ENROLLWARE'S HISTORY (0025)
-- =============================================================================

-- Team alerts.
CREATE TABLE team_alerts (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id           uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  kind                text NOT NULL CONSTRAINT team_alerts_kind_check CHECK (kind IN (
                        'instructor_unconfirmed', 'instructor_cant_teach', 'paid_without_seat', 'certificate_late',
                        'waitlist_skipped', 'roster_missing', 'instructor_drop_after_hours',
                        'class_cancelled_location', 'co_instructor_released',          -- 0026: the last four
                        'class_change_low_moves',                                         -- 0043
                        'roster_note')),                                                  -- 0044
  desk                text NOT NULL CONSTRAINT team_alerts_desk_check CHECK (desk IN (
                        'vendor_relations', 'customer_service', 'va_manager', 'class_processing')),
  title               text NOT NULL CHECK (length(trim(title)) > 0),
  detail              text,
  metro_id            bigint REFERENCES metros (id),
  session_id          bigint REFERENCES sessions (id),
  registration_id     bigint REFERENCES registrations (id),
  link_path           text,
  dedupe_key          text NOT NULL UNIQUE,
  created_at          timestamptz NOT NULL DEFAULT now(),
  handled_at          timestamptz,
  handled_by_user_id  bigint REFERENCES user_accounts (id),
  handled_note        text,
  CHECK ((handled_at IS NULL) = (handled_by_user_id IS NULL))
);
CREATE INDEX team_alerts_open_idx ON team_alerts (desk, created_at) WHERE handled_at IS NULL;
COMMENT ON TABLE team_alerts IS '[OWNED] Something a desk must act on, raised once by the engine (dedupe_key); the Ops Hub shows it on the desk and marks it handled (0025).';

-- Enrollware's history.
CREATE TABLE enrollware_name_maps (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind           text NOT NULL CHECK (kind IN ('course', 'location')),
  enrollware_name text NOT NULL CHECK (length(trim(enrollware_name)) > 0),
  maps_to        text NOT NULL CHECK (length(trim(maps_to)) > 0),
  loaded_by_user_id bigint NOT NULL REFERENCES user_accounts (id),
  loaded_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (kind, enrollware_name)
);
COMMENT ON TABLE enrollware_name_maps IS 'Enrollware course and location names and what they are called here (Bre''s mapping files), used by the Enrollware imports (0025).';

CREATE TABLE enrollware_history_imports (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  file_name           text NOT NULL,
  rows_total          integer NOT NULL CHECK (rows_total >= 0),
  summary             jsonb NOT NULL DEFAULT '{}',
  imported_by_user_id bigint NOT NULL REFERENCES user_accounts (id),
  created_at          timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE enrollware_history_imports IS 'Each Enrollware export loaded as history, and what came of it (0025).';

CREATE TABLE enrollware_history_classes (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  enrollware_class_ref text NOT NULL UNIQUE,
  course_name         text NOT NULL,
  course_family_code  text,
  location_name       text NOT NULL,
  site_id             bigint REFERENCES sites (id),
  starts_local        timestamp NOT NULL,
  instructor_names    text,
  session_id          bigint REFERENCES sessions (id),
  first_import_id     bigint NOT NULL REFERENCES enrollware_history_imports (id),
  updated_import_id   bigint NOT NULL REFERENCES enrollware_history_imports (id),
  created_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX enrollware_history_classes_when_idx ON enrollware_history_classes (starts_local);
COMMENT ON TABLE enrollware_history_classes IS '[COPY] A class as Enrollware had it (0025): kept for history and the cross-check; session_id is the matching class here when there is one. Enrollware is retired, so nothing changes it but a newer export.';

CREATE TABLE enrollware_history_seats (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  class_id            bigint NOT NULL REFERENCES enrollware_history_classes (id) ON DELETE CASCADE,
  row_key             text NOT NULL UNIQUE,
  first_name          text NOT NULL,
  last_name           text NOT NULL,
  email               citext,
  phone_e164          text,
  enrollware_status   text NOT NULL,
  status_group        text NOT NULL CHECK (status_group IN ('completed', 'no_show', 'cancelled', 'booked',
                                                            'waitlisted', 'other')),
  price_cents         integer NOT NULL DEFAULT 0,
  total_cents         integer NOT NULL DEFAULT 0,
  balance_due_cents   integer NOT NULL DEFAULT 0,
  registered_at       timestamp,
  promo_code          text,
  options             text,
  comments            text,
  person_id           bigint REFERENCES people (id),
  first_import_id     bigint NOT NULL REFERENCES enrollware_history_imports (id),
  updated_import_id   bigint NOT NULL REFERENCES enrollware_history_imports (id)
);
CREATE INDEX enrollware_history_seats_email_idx ON enrollware_history_seats (email);
CREATE INDEX enrollware_history_seats_class_idx ON enrollware_history_seats (class_id);
COMMENT ON TABLE enrollware_history_seats IS '[COPY] A student''s registration as Enrollware had it (0025), with its Enrollware status. The customer history the Ops Hub shows; never a seat here.';


-- =============================================================================
-- 0026. STAFF GROUPS, ALERT ROUTING, CLASS CHANGES, HELPER-INSTRUCTOR TIMING
-- =============================================================================
-- Staff groups.
CREATE TABLE staff_groups (
  code         text PRIMARY KEY CHECK (code ~ '^[a-z_]+$'),
  name         text NOT NULL CHECK (length(trim(name)) > 0),
  description  text,
  sort_order   integer NOT NULL DEFAULT 0
);
COMMENT ON TABLE staff_groups IS '[REF] Groups of staff that alerts go to and refund approvers (0026). Not roles: a member keeps their one role.';

CREATE TABLE staff_group_members (
  group_code        text NOT NULL REFERENCES staff_groups (code),
  user_account_id   bigint NOT NULL REFERENCES user_accounts (id),
  added_by_user_id  bigint REFERENCES user_accounts (id),
  added_at          timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (group_code, user_account_id)
);
COMMENT ON TABLE staff_group_members IS '[OWNED] Who is in each staff group (0026), set from the Ops Hub''s settings page.';

-- Which group gets each kind of alert, and how.
CREATE TABLE alert_routes (
  kind                text PRIMARY KEY,
  group_code          text NOT NULL REFERENCES staff_groups (code),
  urgent              boolean NOT NULL DEFAULT false,     -- also posted to Microsoft Teams
  email               boolean NOT NULL DEFAULT true,      -- each member emailed (through GHL)
  updated_by_user_id  bigint REFERENCES user_accounts (id),
  updated_at          timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE alert_routes IS '[OWNED] Who gets each kind of team alert, and whether it is urgent (Teams) or emailed (0026).';


-- While Refund approvers has members, only they, a Superadmin (0029) or the Ops Hub (0031: the hub checks who
-- approves) approve a refund that needs approval.
CREATE FUNCTION trg_refund_approver_group() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.approved_by_user_id IS NOT NULL
     AND EXISTS (SELECT 1 FROM staff_group_members WHERE group_code = 'refund_approvers')
     AND NOT EXISTS (SELECT 1 FROM staff_group_members
                      WHERE group_code = 'refund_approvers' AND user_account_id = NEW.approved_by_user_id)
     AND NOT EXISTS (SELECT 1 FROM user_roles ur JOIN roles ro ON ro.code = ur.role_code
                      WHERE ur.user_account_id = NEW.approved_by_user_id AND ur.revoked_at IS NULL
                        AND (ro.grants_all OR ro.is_service)) THEN
    RAISE EXCEPTION 'user % is not a refund approver', NEW.approved_by_user_id
      USING ERRCODE = 'insufficient_privilege', HINT = 'nbc_refund_approver';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER refunds_approver_group BEFORE INSERT OR UPDATE OF approved_by_user_id ON refunds
  FOR EACH ROW WHEN (NEW.requires_manager_approval)
  EXECUTE FUNCTION trg_refund_approver_group();

-- A helper instructor is never added inside co_instructor_no_add_hours of class (an Airtable sync is left alone),
-- and one secured opens the class up to the room's maximum.
CREATE FUNCTION trg_co_instructor_timing() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  v_starts timestamptz;
  v_hours  integer;
BEGIN
  IF NEW.source = 'airtable' THEN
    RETURN NEW;
  END IF;
  SELECT starts_at INTO v_starts FROM sessions WHERE id = NEW.session_id;
  SELECT coalesce((value #>> '{}')::integer, 24) INTO v_hours FROM app_settings WHERE key = 'co_instructor_no_add_hours';
  IF v_starts < now() + make_interval(hours => coalesce(v_hours, 24)) THEN
    RAISE EXCEPTION 'No helper instructor can be added within % hours of class.', coalesce(v_hours, 24)
      USING ERRCODE = 'check_violation', HINT = 'nbc_co_too_late';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER assignments_co_timing BEFORE INSERT ON assignments
  FOR EACH ROW WHEN (NEW.role = 'co' AND NEW.status = 'assigned')
  EXECUTE FUNCTION trg_co_instructor_timing();

CREATE FUNCTION trg_co_instructor_opens_room() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE sessions SET capacity = room_max_student_count, capacity_basis = 'co_instructor', co_cancelled_at = NULL
   WHERE id = NEW.session_id AND location_type = 'co_instructor' AND status = 'scheduled'
     AND (capacity_basis <> 'co_instructor' OR capacity < room_max_student_count);
  RETURN NULL;
END $$;
CREATE TRIGGER assignments_co_opens_room AFTER INSERT OR UPDATE OF status ON assignments
  FOR EACH ROW WHEN (NEW.role = 'co' AND NEW.status = 'assigned')
  EXECUTE FUNCTION trg_co_instructor_opens_room();

-- A helper instructor leaving (released, removed) takes the extra seats away again, never below the seats taken.
CREATE FUNCTION trg_co_instructor_leaves() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF EXISTS (SELECT 1 FROM assignments WHERE session_id = NEW.session_id AND role = 'co' AND status = 'assigned') THEN
    RETURN NULL;
  END IF;
  UPDATE sessions s
     SET capacity = LEAST(s.room_max_student_count,
                          GREATEST(s.one_instructor_max, a.sold_seats + a.held_seats + a.external_seats)),
         capacity_basis = CASE WHEN GREATEST(s.one_instructor_max, a.sold_seats + a.held_seats + a.external_seats)
                                    <= s.one_instructor_max THEN 'one_instructor' ELSE s.capacity_basis END
    FROM session_availability a
   WHERE s.id = NEW.session_id AND a.session_id = s.id AND s.capacity_basis = 'co_instructor' AND s.status = 'scheduled';
  RETURN NULL;
END $$;
CREATE TRIGGER assignments_co_leaves AFTER UPDATE OF status ON assignments
  FOR EACH ROW WHEN (NEW.role = 'co' AND OLD.status = 'assigned' AND NEW.status <> 'assigned')
  EXECUTE FUNCTION trg_co_instructor_leaves();

-- Class changes: a class replaced by another (date, time or place), and each student's answer.
CREATE TABLE class_changes (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id           uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  from_session_id     bigint NOT NULL REFERENCES sessions (id),
  to_session_id       bigint NOT NULL REFERENCES sessions (id),
  what_changed        text NOT NULL CHECK (what_changed IN ('date', 'time', 'location', 'several')),
  note                text,
  created_by_user_id  bigint REFERENCES user_accounts (id),
  created_at          timestamptz NOT NULL DEFAULT now(),
  CHECK (from_session_id <> to_session_id),
  UNIQUE (from_session_id, to_session_id)
);
COMMENT ON TABLE class_changes IS '[OWNED] A class replaced by another (new date, time or place), with the Airtable records of both through their sessions (0026).';

CREATE TABLE class_change_seats (
  id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  class_change_id   bigint NOT NULL REFERENCES class_changes (id),
  registration_id   bigint NOT NULL REFERENCES registrations (id),
  status            text NOT NULL DEFAULT 'waiting'
                      CHECK (status IN ('waiting', 'accepted', 'declined', 'moved_by_staff', 'closed')),
  responded_at      timestamptz,
  transfer_id       bigint REFERENCES registration_transfers (id),
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now(),
  UNIQUE (class_change_id, registration_id),
  CHECK (status <> 'accepted' OR transfer_id IS NOT NULL)
);
CREATE INDEX class_change_seats_registration_idx ON class_change_seats (registration_id);
COMMENT ON TABLE class_change_seats IS '[OWNED] Each student''s answer to a class change: waiting, accepted (moved), declined, or moved by staff (0026).';




-- =============================================================================
-- 0027. CORPORATE CODES
-- =============================================================================
CREATE TABLE corporate_codes (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id           uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  code                text NOT NULL UNIQUE CHECK (code ~ '^(NBC|BC)-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$'),
  company_name        text NOT NULL CHECK (length(trim(company_name)) > 0),
  poc_user_id         bigint NOT NULL REFERENCES user_accounts (id),
  seats_total         integer NOT NULL CHECK (seats_total > 0 AND seats_total <= 5000),
  course_family_ids   bigint[] NOT NULL DEFAULT '{}',       -- empty: any course
  expires_at          timestamptz NOT NULL,
  status              text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'void')),
  livemode            boolean NOT NULL,
  note                text,
  created_by_user_id  bigint NOT NULL REFERENCES user_accounts (id),
  voided_at           timestamptz,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CHECK (status <> 'void' OR voided_at IS NOT NULL)
);
CREATE INDEX corporate_codes_poc_idx ON corporate_codes (poc_user_id);
COMMENT ON TABLE corporate_codes IS '[OWNED] Seats bought by a company, usable at checkout by anyone with the code until expires_at, for the courses listed (0027).';

CREATE TABLE corporate_code_uses (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  corporate_code_id   bigint NOT NULL REFERENCES corporate_codes (id),
  registration_id     bigint NOT NULL UNIQUE REFERENCES registrations (id),
  order_id            bigint NOT NULL REFERENCES orders (id),
  created_at          timestamptz NOT NULL DEFAULT now(),
  reversed_at         timestamptz
);
CREATE INDEX corporate_code_uses_code_idx ON corporate_code_uses (corporate_code_id) WHERE reversed_at IS NULL;
COMMENT ON TABLE corporate_code_uses IS '[LEDGER] Each seat a corporate code paid for; reversed_at when its order lapsed (0027).';

-- A seat taken from a code: the code is live, the course is allowed, and a seat is left.
CREATE FUNCTION trg_corporate_code_use() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  c corporate_codes%ROWTYPE;
  v_family bigint;
  v_used integer;
BEGIN
  SELECT * INTO c FROM corporate_codes WHERE id = NEW.corporate_code_id FOR NO KEY UPDATE;
  IF c.status <> 'active' OR c.expires_at <= now() THEN
    RAISE EXCEPTION 'corporate code % is not active', c.code USING ERRCODE = 'check_violation';
  END IF;
  SELECT s.course_family_id INTO v_family FROM registrations r JOIN sessions s ON s.id = r.session_id
   WHERE r.id = NEW.registration_id;
  IF cardinality(c.course_family_ids) > 0 AND NOT (v_family = ANY (c.course_family_ids)) THEN
    RAISE EXCEPTION 'corporate code % does not cover this course', c.code USING ERRCODE = 'check_violation';
  END IF;
  SELECT count(*) INTO v_used FROM corporate_code_uses WHERE corporate_code_id = c.id AND reversed_at IS NULL;
  IF v_used >= c.seats_total THEN
    RAISE EXCEPTION 'corporate code % has no seats left', c.code USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER corporate_code_uses_check BEFORE INSERT ON corporate_code_uses
  FOR EACH ROW EXECUTE FUNCTION trg_corporate_code_use();

-- An order that lapses or is cancelled before it's paid gives its seats back.
CREATE FUNCTION trg_order_releases_corporate_seats() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE corporate_code_uses SET reversed_at = now() WHERE order_id = NEW.id AND reversed_at IS NULL;
  RETURN NEW;
END $$;
CREATE TRIGGER orders_release_corporate_seats AFTER UPDATE OF status ON orders
  FOR EACH ROW WHEN (NEW.status IN ('expired', 'cancelled') AND OLD.status IN ('open', 'awaiting_payment'))
  EXECUTE FUNCTION trg_order_releases_corporate_seats();

-- One code generator: a code is never both a credit code and a corporate code.
CREATE FUNCTION trg_code_not_taken() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF (TG_TABLE_NAME = 'credit_codes' AND EXISTS (SELECT 1 FROM corporate_codes WHERE code = NEW.code))
     OR (TG_TABLE_NAME = 'corporate_codes' AND EXISTS (SELECT 1 FROM credit_codes WHERE code = NEW.code)) THEN
    RAISE EXCEPTION 'code % is already taken', NEW.code USING ERRCODE = 'unique_violation';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER credit_codes_code_not_taken BEFORE INSERT ON credit_codes
  FOR EACH ROW EXECUTE FUNCTION trg_code_not_taken();
CREATE TRIGGER corporate_codes_code_not_taken BEFORE INSERT ON corporate_codes
  FOR EACH ROW EXECUTE FUNCTION trg_code_not_taken();


-- 0028 (12/29). INSTRUCTOR PORTAL: only active 1099 instructors can sign in to the instructor portal.
-- Airtable's Instructors table is the source: STATUS Active and Employment Type including 1099, still in Airtable.
-- Everyone else with an instructor account is deactivated (reason 'not_active_1099'), and comes back by itself
-- when Airtable makes them active 1099 again. Staff accounts linked to an instructor record are left alone.

ALTER TABLE instructors
  ADD COLUMN portal_eligible boolean GENERATED ALWAYS AS
    (status = 'active' AND '1099' = ANY (employment_types) AND source_deleted_at IS NULL) STORED;
COMMENT ON COLUMN instructors.portal_eligible IS
  'Active in Airtable, Employment Type 1099, still in Airtable: may sign in to the instructor portal (0028).';

ALTER TABLE user_accounts
  ADD COLUMN deactivated_reason text CONSTRAINT user_accounts_deactivated_reason_check
    CHECK (deactivated_reason IN ('not_active_1099', 'ops_hub_staff'));
COMMENT ON COLUMN user_accounts.deactivated_reason IS
  'Why the account is switched off by the system: not_active_1099 = an instructor who is not active 1099 in Airtable '
  '(0028); ops_hub_staff = works in the Ops Hub, with no booking-app sign-in (0031).';

-- Is this account an instructor-only account (no staff role)?
CREATE FUNCTION is_instructor_only_account(p_user bigint) RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT EXISTS (SELECT 1 FROM user_roles WHERE user_account_id = p_user AND role_code = 'instructor' AND revoked_at IS NULL)
     AND NOT EXISTS (SELECT 1 FROM user_roles WHERE user_account_id = p_user AND role_code IN ('admin', 'customer_service')
                                                AND revoked_at IS NULL)
$$;

-- Apply the rule to one instructor's account.
CREATE FUNCTION apply_instructor_portal_rule() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.user_account_id IS NULL OR NOT is_instructor_only_account(NEW.user_account_id) THEN
    RETURN NULL;
  END IF;
  IF NEW.portal_eligible THEN
    UPDATE user_accounts SET status = 'active', deactivated_reason = NULL, updated_at = now()
     WHERE id = NEW.user_account_id AND status = 'deactivated' AND deactivated_reason = 'not_active_1099';
  ELSE
    UPDATE user_accounts SET status = 'deactivated', deactivated_reason = 'not_active_1099', updated_at = now()
     WHERE id = NEW.user_account_id AND status IN ('active', 'invited');
  END IF;
  RETURN NULL;
END $$;

CREATE TRIGGER trg_instructor_portal_rule
  AFTER INSERT OR UPDATE OF status, employment_types, source_deleted_at, user_account_id ON instructors
  FOR EACH ROW EXECUTE FUNCTION apply_instructor_portal_rule();

-- Refuse to switch an instructor-only account back on while its instructor isn't active 1099.
CREATE FUNCTION refuse_ineligible_instructor_account() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.status = 'active' AND OLD.status IS DISTINCT FROM 'active' AND is_instructor_only_account(NEW.id)
     AND EXISTS (SELECT 1 FROM instructors i WHERE i.user_account_id = NEW.id AND NOT i.portal_eligible) THEN
    RAISE EXCEPTION 'only active 1099 instructors can sign in: this instructor is not Active with Employment Type 1099 in Airtable'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.status = 'active' THEN
    NEW.deactivated_reason := NULL;
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER trg_refuse_ineligible_instructor_account
  BEFORE UPDATE OF status ON user_accounts
  FOR EACH ROW EXECUTE FUNCTION refuse_ineligible_instructor_account();


-- =============================================================================
-- 17. updated_at TRIGGERS
-- =============================================================================
DO $$
DECLARE t text;
BEGIN
  FOR t IN
    SELECT c.table_name FROM information_schema.columns c
    JOIN information_schema.tables tb
      ON tb.table_name = c.table_name AND tb.table_schema = c.table_schema
    WHERE c.table_schema = 'public' AND c.column_name = 'updated_at' AND tb.table_type = 'BASE TABLE'
  LOOP
    EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE ON %I FOR EACH ROW EXECUTE FUNCTION set_updated_at()',
                   t || '_set_updated_at', t);
  END LOOP;
END $$;

COMMIT;


-- 0033: a virtual class is on the built-in online location, and only a virtual class is.
CREATE OR REPLACE FUNCTION trg_session_virtual_site() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF (NEW.delivery_mode = 'virtual') IS DISTINCT FROM (SELECT is_virtual FROM sites WHERE id = NEW.site_id) THEN
    RAISE EXCEPTION 'a virtual class must be on the online location, and only a virtual class can be (session %)',
      NEW.id USING ERRCODE = 'check_violation', HINT = 'nbc_virtual_site';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER sessions_virtual_site BEFORE INSERT OR UPDATE OF site_id, delivery_mode ON sessions
  FOR EACH ROW EXECUTE FUNCTION trg_session_virtual_site();


-- 0034: "Finalize the Class" only with every grade, signature and review box.
CREATE OR REPLACE FUNCTION trg_session_finalize_complete() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE missing text;
BEGIN
  IF NEW.finalized_at IS NULL OR OLD.finalized_at IS NOT NULL THEN
    RETURN NEW;
  END IF;
  IF NEW.roster_verified_at IS NULL OR NEW.class_over_at IS NULL THEN
    missing := 'the roster isn''t verified, or the class isn''t marked over';
  ELSIF coalesce((NEW.finalize_review ->> 'delivered')::boolean, false) IS NOT TRUE
     OR coalesce((NEW.finalize_review ->> 'roster')::boolean, false) IS NOT TRUE
     OR coalesce((NEW.finalize_review ->> 'graded')::boolean, false) IS NOT TRUE THEN
    missing := 'a review box isn''t ticked';
  ELSIF EXISTS (SELECT 1 FROM registrations WHERE session_id = NEW.id AND status IN ('confirmed', 'awaiting_payment')) THEN
    missing := 'a student has no grade (Complete or No show)';
  ELSIF NEW.delivery_mode <> 'virtual' AND EXISTS (
          SELECT 1 FROM registrations r WHERE r.session_id = NEW.id AND r.status = 'completed'
             AND NOT EXISTS (SELECT 1 FROM roster_signatures s WHERE s.registration_id = r.id)) THEN
    missing := 'a student marked Complete hasn''t signed the roster';
  END IF;
  IF missing IS NOT NULL THEN
    RAISE EXCEPTION 'class % can''t be finalized: %', NEW.id, missing
      USING ERRCODE = 'check_violation', HINT = 'nbc_finalize_incomplete';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER sessions_finalize_complete BEFORE UPDATE OF finalized_at ON sessions
  FOR EACH ROW EXECUTE FUNCTION trg_session_finalize_complete();


-- =============================================================================
-- 0038. PRETEND AIRTABLE EDITS (test site only)
-- =============================================================================
CREATE TABLE airtable_practice_changes (
  id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  airtable_record_id   text NOT NULL UNIQUE,
  session_id           bigint NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
  fields               jsonb NOT NULL CHECK (jsonb_typeof(fields) = 'object'),
  made_by_user_id      bigint REFERENCES user_accounts (id),
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX airtable_practice_changes_session ON airtable_practice_changes (session_id);
COMMENT ON TABLE airtable_practice_changes IS
  'Test site only: a pretend Airtable edit of a Class Schedule row (fields by the sync''s own names: status, date, start_time, location), applied on top of the real row by every sync. Never used on the live site.';

-- 0040: promo codes. SC- student credit (credit_codes), BC- business seats (corporate_codes), DC- discounts.
CREATE TABLE discount_codes (
  id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  public_id           uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
  code                text NOT NULL UNIQUE CHECK (code ~ '^DC-[A-Z0-9]{3,24}$'),
  percent_off         integer CHECK (percent_off BETWEEN 1 AND 100),
  amount_off_cents    integer CHECK (amount_off_cents > 0),
  expires_at          timestamptz NOT NULL,
  max_uses            integer CHECK (max_uses > 0),
  course_family_ids   bigint[] NOT NULL DEFAULT '{}',      -- empty: any course
  reason              text NOT NULL CHECK (length(trim(reason)) > 0),
  red_cross_match     boolean NOT NULL DEFAULT false,
  proof               text,                                -- a link or note showing the Red Cross price
  status              text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'void')),
  livemode            boolean NOT NULL,
  created_by_user_id  bigint NOT NULL REFERENCES user_accounts (id),
  voided_at           timestamptz,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  stripe_coupon_id    text,
  stripe_promotion_code_id text,
  CONSTRAINT discount_codes_one_kind CHECK ((percent_off IS NULL) <> (amount_off_cents IS NULL)),
  CONSTRAINT discount_codes_proof CHECK (NOT red_cross_match OR length(trim(coalesce(proof, ''))) > 0),
  CHECK (status <> 'void' OR voided_at IS NOT NULL)
);
COMMENT ON TABLE discount_codes IS '[OWNED] A DC- promo code (0040): percent or dollars off an order until expires_at, optionally limited to some courses and a number of uses. A Red Cross price match needs proof.';
COMMENT ON COLUMN discount_codes.stripe_promotion_code_id IS 'The same code in Stripe (0041): checkout hands it to Stripe, which takes the discount off.';

CREATE TABLE discount_code_uses (
  id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  discount_code_id  bigint NOT NULL REFERENCES discount_codes (id),
  order_id          bigint NOT NULL UNIQUE REFERENCES orders (id),
  amount_cents      integer NOT NULL CHECK (amount_cents > 0),
  created_at        timestamptz NOT NULL DEFAULT now(),
  reversed_at       timestamptz
);
CREATE INDEX discount_code_uses_code_idx ON discount_code_uses (discount_code_id) WHERE reversed_at IS NULL;
COMMENT ON TABLE discount_code_uses IS '[LEDGER] A DC- code used on an order (0040); reversed_at when the order lapses or is cancelled unpaid.';

-- A use: the code is live, from the same site (test or live), for this course, with uses left.
CREATE FUNCTION trg_discount_code_use() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE c discount_codes%ROWTYPE; o record; v_used integer;
BEGIN
  SELECT * INTO c FROM discount_codes WHERE id = NEW.discount_code_id FOR NO KEY UPDATE;
  IF c.status <> 'active' OR c.expires_at <= now() THEN
    RAISE EXCEPTION 'discount code % is not active', c.code USING ERRCODE = 'check_violation';
  END IF;
  SELECT o2.livemode, (SELECT s.course_family_id FROM registrations r JOIN sessions s ON s.id = r.session_id
                         WHERE r.order_id = o2.id LIMIT 1) AS course_family_id
    INTO o FROM orders o2 WHERE o2.id = NEW.order_id;
  IF o.livemode IS DISTINCT FROM c.livemode THEN
    RAISE EXCEPTION 'discount code % is from the other site', c.code USING ERRCODE = 'check_violation';
  END IF;
  IF cardinality(c.course_family_ids) > 0 AND NOT (o.course_family_id = ANY (c.course_family_ids)) THEN
    RAISE EXCEPTION 'discount code % does not cover this course', c.code USING ERRCODE = 'check_violation';
  END IF;
  IF c.max_uses IS NOT NULL THEN
    SELECT count(*) INTO v_used FROM discount_code_uses WHERE discount_code_id = c.id AND reversed_at IS NULL;
    IF v_used >= c.max_uses THEN
      RAISE EXCEPTION 'discount code % is used up', c.code USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER discount_code_uses_check BEFORE INSERT ON discount_code_uses
  FOR EACH ROW EXECUTE FUNCTION trg_discount_code_use();

-- An order that lapses or is cancelled before it's paid gives the use back.
CREATE FUNCTION trg_order_releases_discount() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE discount_code_uses SET reversed_at = now() WHERE order_id = NEW.id AND reversed_at IS NULL;
  RETURN NEW;
END $$;
CREATE TRIGGER orders_release_discount AFTER UPDATE OF status ON orders
  FOR EACH ROW WHEN (NEW.status IN ('expired', 'cancelled') AND OLD.status IN ('open', 'awaiting_payment'))
  EXECUTE FUNCTION trg_order_releases_discount();
