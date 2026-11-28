-- Remote Desktop Access module — unified VNC (RFB, TCP 5900) via Apache Guacamole.
--
-- 1) Per-device remote-desktop settings on `devices`.
-- 2) `device_remote_credentials` — the VNC password, readable ONLY by the backend.
-- 3) `remote_access_sessions` — one audit row per browser connection.
--
-- Conventions follow schema.sql / 004: UUID + gen_random_uuid(), TIMESTAMPTZ
-- DEFAULT NOW(), RLS enabled, HOD sees all, lab in-charge sees own lab.
-- Safe to re-run, and safe to run on top of the earlier (RDP) draft of 007.
--
-- WHY THE PASSWORD IS NOT A COLUMN ON `devices`:
--   The UI runs `supabase.from('devices').select('*')` (Frontend/src/api/client.js)
--   and RLS only filters ROWS, never columns. A vnc_password column on `devices`
--   would be delivered to every browser on every inventory load, and anyone with
--   a session could read it straight from the Supabase API and connect to VNC
--   directly, bypassing Syntrix auth and auditing. It therefore lives in its own
--   table with RLS on and NO policies: invisible to anon/authenticated, readable
--   only through the backend's service-role key.

-- ── 1. devices ────────────────────────────────────────────────────────────
ALTER TABLE devices ADD COLUMN IF NOT EXISTS remote_protocol     TEXT DEFAULT 'vnc'
  CHECK (remote_protocol = 'vnc');
ALTER TABLE devices ADD COLUMN IF NOT EXISTS remote_port         INTEGER DEFAULT 5900;
ALTER TABLE devices ADD COLUMN IF NOT EXISTS remote_enabled      BOOLEAN DEFAULT FALSE;
ALTER TABLE devices ADD COLUMN IF NOT EXISTS remote_last_checked TIMESTAMPTZ;
-- Optional, non-secret: Linux account for the headless TigerVNC fallback
-- (only used when the PC has no X11 display :0, see setup_remote_access.yml).
ALTER TABLE devices ADD COLUMN IF NOT EXISTS remote_username     TEXT;

-- If the earlier RDP draft of this migration was already applied, converge it.
ALTER TABLE devices DROP CONSTRAINT IF EXISTS devices_remote_protocol_check;
UPDATE devices SET remote_protocol = 'vnc' WHERE remote_protocol IS DISTINCT FROM 'vnc';
UPDATE devices SET remote_port = 5900      WHERE remote_port IS NULL OR remote_port = 3389;
ALTER TABLE devices ALTER COLUMN remote_protocol SET DEFAULT 'vnc';
ALTER TABLE devices ALTER COLUMN remote_port     SET DEFAULT 5900;
ALTER TABLE devices ADD CONSTRAINT devices_remote_protocol_check CHECK (remote_protocol = 'vnc');

-- ── 2. VNC password (backend-only) ────────────────────────────────────────
CREATE TABLE IF NOT EXISTS device_remote_credentials (
  device_id    UUID PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
  vnc_password TEXT NOT NULL,                 -- 8 chars: the VNC auth maximum
  updated_at   TIMESTAMPTZ DEFAULT NOW()
);

ALTER TABLE device_remote_credentials ENABLE ROW LEVEL SECURITY;
-- Deliberately NO policies. Supabase grants new tables to anon/authenticated by
-- default, so revoke as well (defence in depth). The service role bypasses RLS.
REVOKE ALL ON device_remote_credentials FROM anon, authenticated;

-- ── 3. Audit trail ────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS remote_access_sessions (
  id            UUID DEFAULT gen_random_uuid() PRIMARY KEY,
  device_id     UUID REFERENCES devices(id) ON DELETE CASCADE,
  -- same FK convention as jobs.created_by; SET NULL keeps the audit trail
  -- if the user is later deleted.
  user_id       UUID REFERENCES profiles(id) ON DELETE SET NULL,
  protocol      TEXT NOT NULL DEFAULT 'vnc',
  status        TEXT NOT NULL DEFAULT 'connecting'
                CHECK (status IN ('connecting', 'active', 'closed', 'error')),
  started_at    TIMESTAMPTZ DEFAULT NOW(),
  ended_at      TIMESTAMPTZ,
  error_message TEXT
);
ALTER TABLE remote_access_sessions ALTER COLUMN protocol SET DEFAULT 'vnc';

CREATE INDEX IF NOT EXISTS idx_remote_sessions_device  ON remote_access_sessions (device_id);
CREATE INDEX IF NOT EXISTS idx_remote_sessions_started ON remote_access_sessions (started_at DESC);

ALTER TABLE remote_access_sessions ENABLE ROW LEVEL SECURITY;

-- Read-only for the browser. Only the backend (service role, bypasses RLS)
-- writes audit rows, so there are intentionally no INSERT/UPDATE policies.
DROP POLICY IF EXISTS "HOD sees all remote sessions" ON remote_access_sessions;
CREATE POLICY "HOD sees all remote sessions" ON remote_access_sessions
  FOR SELECT USING (
    (SELECT role FROM profiles WHERE id = auth.uid()) = 'hod'
  );

DROP POLICY IF EXISTS "In-Charge sees own lab remote sessions" ON remote_access_sessions;
CREATE POLICY "In-Charge sees own lab remote sessions" ON remote_access_sessions
  FOR SELECT USING (
    device_id IN (SELECT id FROM devices)   -- devices' own RLS already filters by lab
  );
