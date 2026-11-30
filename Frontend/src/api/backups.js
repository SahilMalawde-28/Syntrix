// src/api/backups.js
//
// REST client for the Versioned Backups module (backend/routers/backups.py, mounted at
// /api/backups on the FastAPI backend, port 8080). Authenticated with the signed-in
// user's Supabase JWT, exactly like api/remoteAccess.js.

import { supabase } from './client';

// Backend defaults to the same host the UI was loaded from, port 8080.
const BACKEND_URL = (
  import.meta.env.VITE_BACKEND_URL || `${window.location.protocol}//${window.location.hostname}:8080`
).replace(/\/$/, '');

export const BACKUPS_API = `${BACKEND_URL}/api/backups`;

async function accessToken() {
  const { data: { session } } = await supabase.auth.getSession();
  if (!session) throw new Error('Not signed in');
  return session.access_token;
}

async function call(path, { method = 'GET', body } = {}) {
  const token = await accessToken();
  let res;
  try {
    res = await fetch(`${BACKUPS_API}${path}`, {
      method,
      headers: { Authorization: `Bearer ${token}`, ...(body ? { 'Content-Type': 'application/json' } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch {
    throw new Error(`Cannot reach the Syntrix backend at ${BACKEND_URL}`);
  }
  if (!res.ok) {
    let detail = '';
    try {
      const j = await res.json();
      detail = Array.isArray(j.detail) ? j.detail.map((d) => d.msg).join('; ') : j.detail;
    } catch { /* not JSON */ }
    throw new Error(detail || `Request failed (${res.status})`);
  }
  return res.json();
}

export const listBackupDevices = () => call('/devices');
export const getDefaults = (osFamily) => call(`/defaults/${osFamily}`);
export const listProfiles = (deviceId) => call(`/profiles?device_id=${encodeURIComponent(deviceId)}`);
export const saveProfile = (profile) => call('/profiles', { method: 'POST', body: profile });
export const createSnapshot = (profileId, commitMessage, force = false) =>
  call(`/snapshot/${profileId}`, { method: 'POST', body: { commit_message: commitMessage, force } });
export const listVersions = (deviceId) => call(`/versions/${deviceId}`);
export const getVersion = (versionId) => call(`/version/${versionId}`);
export const diffVersions = (baseId, compareId) =>
  call(`/diff?base_version_id=${encodeURIComponent(baseId)}&compare_version_id=${encodeURIComponent(compareId)}`);
export const restoreVersion = (body) => call('/restore', { method: 'POST', body });
export const jobStatus = (jobId, since = 0) => call(`/jobs/${jobId}?since=${since}`);
