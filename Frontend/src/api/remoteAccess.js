// src/api/remoteAccess.js
//
// REST + WebSocket endpoints of the Remote Desktop module (backend/routers/
// remote_access.py). Unlike most pages these go through the FastAPI backend
// (not Supabase directly), authenticated with the signed-in user's JWT.

import { supabase } from './client';

// Backend defaults to the same host the UI was loaded from, port 8080.
const BACKEND_URL = (
  import.meta.env.VITE_BACKEND_URL || `${window.location.protocol}//${window.location.hostname}:8080`
).replace(/\/$/, '');

// ws:// for http://, wss:// for https:// (browsers block ws:// from https pages).
export const WS_BASE_URL = (
  import.meta.env.VITE_WS_BASE_URL || BACKEND_URL.replace(/^http/, 'ws')
).replace(/\/$/, '');

export const REMOTE_API = `${BACKEND_URL}/api/remote-access`;

export async function accessToken() {
  const { data: { session } } = await supabase.auth.getSession();   // refreshes if near expiry
  if (!session) throw new Error('Not signed in');
  return session.access_token;
}

async function call(path, options = {}) {
  const token = await accessToken();
  let res;
  try {
    res = await fetch(`${REMOTE_API}${path}`, {
      ...options,
      headers: { Authorization: `Bearer ${token}`, ...(options.headers || {}) },
    });
  } catch {
    throw new Error(`Cannot reach the Syntrix backend at ${BACKEND_URL}`);
  }
  if (!res.ok) {
    let detail = '';
    try { detail = (await res.json()).detail; } catch { /* not JSON */ }
    throw new Error(detail || `Request failed (${res.status})`);
  }
  return res.json();
}

/** All devices the user may access + live `is_port_open`. Pass id to refresh one. */
export const listRemoteDevices = (deviceId) =>
  call(deviceId ? `/devices?device_id=${encodeURIComponent(deviceId)}` : '/devices');

export const prepareHost = (deviceId) => call(`/prepare/${deviceId}`, { method: 'POST' });

export const prepareStatus = (deviceId, since = 0) =>
  call(`/prepare/${deviceId}/status?since=${since}`);

/** Tunnel base URL (NO query string — guacamole-common-js appends "?"+connect-data itself). */
export const tunnelUrl = (deviceId) => `${WS_BASE_URL}/api/remote-access/ws/${deviceId}`;
