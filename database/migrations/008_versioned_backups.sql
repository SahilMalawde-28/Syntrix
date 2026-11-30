-- Versioned Configuration & Backup module (/backups).
--
-- backup_profiles : what to back up on one device (custom paths or OS defaults)
-- backup_versions : immutable snapshots v1, v2, v3... per profile (manifest + SHA-256)
-- backup_jobs     : one row per snapshot / restore run (live logs, audit)
--
-- Conventions follow schema.sql / 004 / 007: UUID + gen_random_uuid(),
-- TIMESTAMPTZ DEFAULT NOW(), RLS enabled, HOD sees all, lab in-charge sees own lab
-- (via devices' own RLS). Only the backend (service-role key, bypasses RLS) writes,
-- so there are intentionally no INSERT/UPDATE/DELETE policies. Safe to re-run.
--
-- NOTE: migrations 005/006 are not present in this repo; this file only depends on
-- `devices` (schema.sql) and `profiles` (schema.sql).

-- ── 1. backup_profiles ────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS backup_profiles (
  id                      UUID DEFAULT gen_random_uuid() PRIMARY KEY,
  device_id               UUID NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
  name                    TEXT NOT NULL,
  use_defaults            BOOLEAN NOT NULL DEFAULT TRUE,
  custom_paths            JSONB NOT NULL DEFAULT '[]'::jsonb,     -- [{ "path": "...", "type": "file" | "folder" }]
  exclude_patterns        JSONB NOT NULL DEFAULT '["node_modules", ".git", "__pycache__", ".venv", "*.tmp"]'::jsonb,
  include_system_settings BOOLEAN NOT NULL DEFAULT TRUE,
  created_by              UUID REFERENCES profiles(id) ON DELETE SET NULL,
  created_at              TIMESTAMPTZ DEFAULT NOW(),
  updated_at              TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_backup_profiles_device ON backup_profiles (device_id);

-- ── 2. backup_versions ────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS backup_versions (
  id              UUID DEFAULT gen_random_uuid() PRIMARY KEY,
  profile_id      UUID NOT NULL REFERENCES backup_profiles(id) ON DELETE CASCADE,
  device_id       UUID NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
  version_number  INTEGER NOT NULL,
  commit_message  TEXT NOT NULL,
  os_family       TEXT NOT NULL CHECK (os_family IN ('windows', 'linux')),
  archive_path    TEXT NOT NULL,              -- relative to BACKUP_VAULT_DIR
  archive_sha256  TEXT NOT NULL,
  size_bytes      BIGINT NOT NULL,
  file_count      INTEGER NOT NULL,
  manifest        JSONB NOT NULL,             -- relative_path -> { sha256, size, category, ... }
  created_by      UUID REFERENCES profiles(id) ON DELETE SET NULL,
  created_at      TIMESTAMPTZ DEFAULT NOW(),
  UNIQUE (profile_id, version_number)         -- also guards concurrent snapshots
);
CREATE INDEX IF NOT EXISTS idx_backup_versions_device  ON backup_versions (device_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_backup_versions_profile ON backup_versions (profile_id, version_number DESC);

-- ── 3. backup_jobs ────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS backup_jobs (
  id               UUID DEFAULT gen_random_uuid() PRIMARY KEY,
  job_type         TEXT NOT NULL CHECK (job_type IN ('snapshot', 'restore')),
  source_device_id UUID REFERENCES devices(id) ON DELETE SET NULL,
  target_device_id UUID REFERENCES devices(id) ON DELETE SET NULL,
  version_id       UUID REFERENCES backup_versions(id) ON DELETE SET NULL,  -- NULL until a snapshot is stored
  status           TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'completed', 'failed')),
  logs             TEXT DEFAULT '',
  created_by       UUID REFERENCES profiles(id) ON DELETE SET NULL,
  started_at       TIMESTAMPTZ DEFAULT NOW(),
  completed_at     TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_backup_jobs_started ON backup_jobs (started_at DESC);
CREATE INDEX IF NOT EXISTS idx_backup_jobs_source  ON backup_jobs (source_device_id);

-- ── RLS: read-only for the browser ────────────────────────────────────────
ALTER TABLE backup_profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE backup_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE backup_jobs     ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "HOD sees all backup profiles" ON backup_profiles;
CREATE POLICY "HOD sees all backup profiles" ON backup_profiles
  FOR SELECT USING ((SELECT role FROM profiles WHERE id = auth.uid()) = 'hod');
DROP POLICY IF EXISTS "In-Charge sees own lab backup profiles" ON backup_profiles;
CREATE POLICY "In-Charge sees own lab backup profiles" ON backup_profiles
  FOR SELECT USING (device_id IN (SELECT id FROM devices));   -- devices' RLS filters by lab

DROP POLICY IF EXISTS "HOD sees all backup versions" ON backup_versions;
CREATE POLICY "HOD sees all backup versions" ON backup_versions
  FOR SELECT USING ((SELECT role FROM profiles WHERE id = auth.uid()) = 'hod');
DROP POLICY IF EXISTS "In-Charge sees own lab backup versions" ON backup_versions;
CREATE POLICY "In-Charge sees own lab backup versions" ON backup_versions
  FOR SELECT USING (device_id IN (SELECT id FROM devices));

DROP POLICY IF EXISTS "HOD sees all backup jobs" ON backup_jobs;
CREATE POLICY "HOD sees all backup jobs" ON backup_jobs
  FOR SELECT USING ((SELECT role FROM profiles WHERE id = auth.uid()) = 'hod');
DROP POLICY IF EXISTS "In-Charge sees own lab backup jobs" ON backup_jobs;
CREATE POLICY "In-Charge sees own lab backup jobs" ON backup_jobs
  FOR SELECT USING (
    source_device_id IN (SELECT id FROM devices)
    OR target_device_id IN (SELECT id FROM devices)
  );
