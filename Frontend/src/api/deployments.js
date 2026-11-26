// src/api/deployments.js
//
// Data layer for the Software & File Deployment page. Everything here goes
// through the signed-in user's Supabase session, so RLS applies to every call.
// There is no privileged client code and no endpoint-credential handling.
//
// Flow:  registerArtifact -> uploadObject(s) -> finalizeArtifact -> createDeployment
//        (the FastAPI runner then claims the job from the existing queue)

import { supabase } from './client';
import { checkRelativePath, ext } from '../lib/deployValidation';

export const BUCKET = 'deployment-artifacts';
export const MAX_UPLOAD_MB = Number(import.meta.env.VITE_DEPLOY_MAX_MB || 500);
export const MAX_FOLDER_FILES = Number(import.meta.env.VITE_DEPLOY_MAX_FOLDER_FILES || 2000);
const BACKEND_URL = (import.meta.env.VITE_BACKEND_URL || '').replace(/\/$/, '');

// ---------------------------------------------------------------- hashing
export async function sha256Hex(blob) {
  if (!globalThis.crypto?.subtle) {
    throw new Error('SHA-256 needs a secure context (https:// or localhost). Open the app over HTTPS.');
  }
  const buf = await blob.arrayBuffer();
  const digest = await crypto.subtle.digest('SHA-256', buf);
  return Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, '0')).join('');
}

const textSha256 = (s) => sha256Hex(new Blob([s]));

// ---------------------------------------------------------------- upload
async function authHeaders() {
  const { data: { session } } = await supabase.auth.getSession();
  if (!session) throw new Error('Not signed in');
  return { Authorization: `Bearer ${session.access_token}`, apikey: import.meta.env.VITE_SUPABASE_ANON_KEY };
}

/** PUT-style upload with REAL byte progress (supabase-js exposes none). */
export async function uploadObject(path, file, onProgress, signal) {
  const headers = await authHeaders();
  const url = `${import.meta.env.VITE_SUPABASE_URL}/storage/v1/object/${BUCKET}/${path.split('/').map(encodeURIComponent).join('/')}`;
  await new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', url);
    Object.entries(headers).forEach(([k, v]) => xhr.setRequestHeader(k, v));
    xhr.setRequestHeader('x-upsert', 'false');
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.upload.onprogress = (e) => e.lengthComputable && onProgress?.(e.loaded, e.total);
    xhr.onload = () => (xhr.status >= 200 && xhr.status < 300
      ? resolve()
      : reject(new Error(`Upload failed (${xhr.status}): ${(() => { try { return JSON.parse(xhr.responseText).message; } catch { return xhr.responseText; } })()}`)));
    xhr.onerror = () => reject(new Error('Network error during upload'));
    xhr.onabort = () => reject(new Error('Upload cancelled'));
    signal?.addEventListener('abort', () => xhr.abort());
    xhr.send(file);
  });
}

async function insertArtifact(row) {
  const { error } = await supabase.from('deployment_artifacts').insert(row);
  if (error) throw new Error(`Could not register artifact: ${error.message}`);
}

async function finalizeArtifact(id) {
  const { error } = await supabase.from('deployment_artifacts').update({ status: 'uploaded' }).eq('id', id);
  if (error) throw new Error(`Could not finalise artifact: ${error.message}`);
}

const labFor = (profile) => (profile.role === 'hod' ? null : profile.assigned_lab);

/**
 * Upload ONE file (installer / patch / file payload).
 * onProgress({phase, loaded, total})
 */
export async function uploadFileArtifact({ file, type, os, name, description, profile, labId, onProgress, signal }) {
  if (file.size > MAX_UPLOAD_MB * 1048576) throw new Error(`File is ${(file.size / 1048576).toFixed(0)} MB; limit is ${MAX_UPLOAD_MB} MB`);
  onProgress?.({ phase: 'hashing', loaded: 0, total: file.size });
  const sha256 = await sha256Hex(file);
  const id = crypto.randomUUID();
  await insertArtifact({
    id, name: name || file.name, description: description || null, artifact_type: type,
    original_filename: file.name, storage_path: `${id}/payload`, file_size: file.size, file_count: 1,
    sha256, operating_system: os, lab_id: labFor(profile) ?? labId ?? null, uploaded_by: profile.id,
  });
  await uploadObject(`${id}/payload`, file, (loaded, total) => onProgress?.({ phase: 'uploading', loaded, total }), signal);
  await finalizeArtifact(id);
  return { id, sha256, size: file.size, filename: file.name, name: name || file.name, ext: ext(file.name) };
}

/**
 * Upload a whole folder preserving relative paths. `files` is a FileList from
 * <input webkitdirectory>. Each file is stored at <artifact>/f/<n>; the
 * manifest maps keys back to relative paths so storage keys never contain
 * user-controlled names.
 */
export async function uploadFolderArtifact({ files, os, name, description, profile, labId, onProgress, signal }) {
  const list = Array.from(files);
  if (!list.length) throw new Error('The selected folder is empty');
  if (list.length > MAX_FOLDER_FILES) throw new Error(`Folder has ${list.length} files; limit is ${MAX_FOLDER_FILES}`);
  const root = (list[0].webkitRelativePath || '').split('/')[0];
  const items = list.map((f) => ({ file: f, path: (f.webkitRelativePath || f.name).split('/').slice(1).join('/') }));
  const total = items.reduce((n, i) => n + i.file.size, 0);
  if (total > MAX_UPLOAD_MB * 1048576) throw new Error(`Folder is ${(total / 1048576).toFixed(0)} MB; limit is ${MAX_UPLOAD_MB} MB`);
  for (const it of items) {
    const bad = checkRelativePath(os, it.path);
    if (bad) throw new Error(`Cannot deploy "${it.path}": ${bad}`);
  }
  const seen = new Set();
  for (const it of items) {
    const k = os === 'windows' ? it.path.toLowerCase() : it.path;
    if (seen.has(k)) throw new Error(`Duplicate path in folder: ${it.path}`);
    seen.add(k);
  }

  const manifest = [];
  let hashed = 0;
  for (let i = 0; i < items.length; i += 1) {
    onProgress?.({ phase: 'hashing', loaded: hashed, total, file: items[i].path });
    // eslint-disable-next-line no-await-in-loop
    const sha = await sha256Hex(items[i].file);
    hashed += items[i].file.size;
    manifest.push({ path: items[i].path, size: items[i].file.size, sha256: sha, key: `f/${i}` });
  }
  // Canonical text MUST match backend/deployment_runner.py (hash of manifest in key order)
  const canon = manifest.map((m) => `${m.sha256}  ${m.size}  ${m.path}\n`).join('');
  const sha256 = await textSha256(canon);

  const id = crypto.randomUUID();
  await insertArtifact({
    id, name: name || root || 'folder', description: description || null, artifact_type: 'folder',
    original_filename: root || 'folder', storage_path: `${id}/`, file_size: total, file_count: items.length,
    sha256, manifest, operating_system: os, lab_id: labFor(profile) ?? labId ?? null, uploaded_by: profile.id,
  });

  let done = 0;
  const queue = items.map((it, i) => ({ it, i }));
  const worker = async () => {
    while (queue.length) {
      const { it, i } = queue.shift();
      let last = 0;
      // eslint-disable-next-line no-await-in-loop
      await uploadObject(`${id}/f/${i}`, it.file, (loaded) => {
        onProgress?.({ phase: 'uploading', loaded: done + loaded, total, file: it.path, filesDone: i });
        last = loaded;
      }, signal);
      done += it.file.size || last;
    }
  };
  await Promise.all([worker(), worker(), worker()]);
  await finalizeArtifact(id);
  return { id, sha256, size: total, fileCount: items.length, name: name || root || 'folder', filename: root };
}

// ---------------------------------------------------------------- devices
export async function fetchDevices() {
  const { data, error } = await supabase
    .from('devices')
    .select('id,hostname,ip_address,os_type,lab_id,is_online,last_seen')
    .order('hostname');
  if (error) throw new Error(error.message);
  return data || [];
}

// ---------------------------------------------------------------- deployments
export async function createDeployment(payload) {
  const { data, error } = await supabase.rpc('create_deployment_job', { p: { ...payload, confirmed: true } });
  if (error) throw new Error(error.message);
  wakeBackend();
  return data; // { job_id, deployment_id }
}

/** Best-effort: poke the existing /sync-now so the poller doesn't wait for its interval. */
export function wakeBackend() {
  if (!BACKEND_URL) return;
  fetch(`${BACKEND_URL}/sync-now`, { method: 'POST' }).catch(() => {});
}

export async function requestCancel(deploymentId) {
  const { error } = await supabase.from('deployment_jobs').update({ cancel_requested: true }).eq('id', deploymentId);
  if (error) throw new Error(error.message);
}

const DEP_COLS = '*, jobs(id,status,created_at,started_at,finished_at,target_lab,output_log), artifact:deployment_artifacts(id,name,original_filename,file_size,file_count,sha256,status,expires_at)';

export async function listDeployments(limit = 50) {
  const { data, error } = await supabase
    .from('deployment_jobs').select(DEP_COLS).order('created_at', { ascending: false }).limit(limit);
  if (error) throw new Error(error.message);
  return data || [];
}

const HOST_COLS = 'job_id,hostname,status,phase,progress,exit_code,error_summary,attempts,started_at,completed_at,updated_at';

export async function getHostStatuses(jobIds) {
  if (!jobIds.length) return [];
  const { data, error } = await supabase.from('job_host_status').select(HOST_COLS).in('job_id', jobIds);
  if (error) throw new Error(error.message);
  return data || [];
}

/** Heavy columns (live/final output) are fetched only for the device being inspected. */
export async function getHostLog(jobId, hostname) {
  const { data, error } = await supabase.from('job_host_status')
    .select('status,stdout,stderr,exit_code,error_summary,phase,progress').eq('job_id', jobId).eq('hostname', hostname).maybeSingle();
  if (error) throw new Error(error.message);
  return data;
}

/** Realtime is an optimisation; callers must also poll. Returns an unsubscribe fn. */
export function subscribeDeployments(onChange) {
  const ch = supabase
    .channel(`deployments-${Math.random().toString(36).slice(2)}`)
    .on('postgres_changes', { event: '*', schema: 'public', table: 'job_host_status' }, onChange)
    .on('postgres_changes', { event: '*', schema: 'public', table: 'jobs', filter: 'domain=eq.deploy' }, onChange)
    .subscribe();
  return () => supabase.removeChannel(ch);
}

export const ACTIVE = ['pending', 'running'];
export const HOST_OK = ['success', 'skipped'];
export const HOST_BAD = ['failed', 'unreachable'];
