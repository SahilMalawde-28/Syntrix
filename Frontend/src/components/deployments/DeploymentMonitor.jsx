// src/components/deployments/DeploymentMonitor.jsx
// Active + historical deployments. Every number comes from persisted rows
// (jobs / deployment_jobs / job_host_status) — nothing is simulated.
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Card, CardHeader, ProgressBar, Spinner, TerminalOutput } from '../ui';
import { Modal, Notice, StatusChip, fmtTime } from './shared';
import {
  listDeployments, getHostStatuses, getHostLog, subscribeDeployments, requestCancel, createDeployment,
  ACTIVE, HOST_OK, HOST_BAD,
} from '../../api/deployments';
import { fmtBytes } from '../../lib/deployValidation';

const TERMINAL = ['success', 'skipped', 'failed', 'unreachable', 'cancelled'];

export function summarise(dep, hostRows) {
  const byHost = Object.fromEntries(hostRows.map((h) => [h.hostname, h]));
  const rows = dep.target_devices.map((h) => byHost[h] || { hostname: h, status: 'pending', progress: 0 });
  const c = (f) => rows.filter(f).length;
  const total = rows.length;
  const done = c((r) => TERMINAL.includes(r.status));
  return {
    rows, total,
    success: c((r) => HOST_OK.includes(r.status)),
    failed: c((r) => HOST_BAD.includes(r.status)),
    running: c((r) => r.status === 'running'),
    cancelled: c((r) => r.status === 'cancelled'),
    pending: c((r) => r.status === 'pending'),
    completion: total ? Math.round((done / total) * 100) : 0,
  };
}

const typeLabel = (d) => ({ application: 'Application', patch: 'Patch', file: 'File', folder: 'Folder' }[d.deployment_type]);
const title = (d) => d.artifact?.name
  || (d.patch_mode === 'update_all' ? 'System-wide update' : (d.packages || []).join(', ') || d.patch_mode);

export default function DeploymentMonitor({ devices, selectedJobId, onSelect }) {
  const [deps, setDeps] = useState([]);
  const [hosts, setHosts] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [logFor, setLogFor] = useState(null);       // { jobId, hostname }
  const [log, setLog] = useState(null);
  const [confirm, setConfirm] = useState(null);     // 'cancel' | 'retry'
  const [busy, setBusy] = useState(false);
  const [actionErr, setActionErr] = useState('');
  const timer = useRef(null);

  const refresh = useCallback(async () => {
    try {
      const d = await listDeployments(50);
      const h = await getHostStatuses(d.map((x) => x.job_id));
      setDeps(d); setHosts(h); setError('');
    } catch (e) { setError(e.message); } finally { setLoading(false); }
  }, []);

  const anyActive = deps.some((d) => ACTIVE.includes(d.jobs?.status));
  useEffect(() => { refresh(); }, [refresh]);
  useEffect(() => {
    clearInterval(timer.current);
    timer.current = setInterval(refresh, anyActive ? 2000 : 10000);
    return () => clearInterval(timer.current);
  }, [anyActive, refresh]);
  useEffect(() => {
    let t;
    const off = subscribeDeployments(() => { clearTimeout(t); t = setTimeout(refresh, 400); });
    return () => { clearTimeout(t); off(); };
  }, [refresh]);

  const sel = deps.find((d) => d.job_id === selectedJobId) || null;
  const selHosts = useMemo(() => (sel ? hosts.filter((h) => h.job_id === sel.job_id) : []), [sel, hosts]);
  const sum = sel ? summarise(sel, selHosts) : null;
  const byHostname = useMemo(() => Object.fromEntries(devices.map((d) => [d.hostname, d])), [devices]);
  const isActive = sel && ACTIVE.includes(sel.jobs?.status);
  const retryable = sel && !isActive && sum.rows.filter((r) => ['failed', 'unreachable', 'cancelled'].includes(r.status));
  const artifactOk = !sel?.artifact_id || (sel.artifact && ['uploaded', 'verified'].includes(sel.artifact.status) && new Date(sel.artifact.expires_at) > new Date());

  // live log drawer
  useEffect(() => {
    if (!logFor) { setLog(null); return undefined; }
    let stop = false;
    const load = async () => {
      try { const r = await getHostLog(logFor.jobId, logFor.hostname); if (!stop) setLog(r); } catch { /* keep last */ }
    };
    load();
    const t = setInterval(load, 2000);
    return () => { stop = true; clearInterval(t); };
  }, [logFor]);

  async function doCancel() {
    setBusy(true); setActionErr('');
    try { await requestCancel(sel.id); setConfirm(null); refresh(); } catch (e) { setActionErr(e.message); } finally { setBusy(false); }
  }
  async function doRetry() {
    setBusy(true); setActionErr('');
    try {
      const res = await createDeployment({
        deployment_type: sel.deployment_type, target_os: sel.target_os, target_lab: sel.jobs.target_lab,
        artifact_id: sel.artifact_id, destination_path: sel.destination_path, dest_filename: sel.dest_filename,
        installation_arguments: sel.installation_arguments, verify_name: sel.verify_name,
        overwrite_existing: sel.overwrite_existing, merge_existing: sel.merge_existing, file_mode: sel.file_mode,
        reboot_after: sel.reboot_after, allow_script_execution: sel.allow_script_execution, patch_mode: sel.patch_mode,
        packages: sel.packages, full_update_approved: sel.full_update_approved,
        target_devices: retryable.map((r) => r.hostname), retry_of: sel.id,
      });
      setConfirm(null); await refresh(); onSelect(res.job_id);
    } catch (e) { setActionErr(e.message); } finally { setBusy(false); }
  }

  const logLines = log ? [
    ...(log.error_summary ? [`ERROR: ${log.error_summary}`, ''] : []),
    ...(log.stdout || '').split('\n'),
    ...(log.stderr ? ['', '----- stderr -----', ...log.stderr.split('\n')] : []),
  ] : [];

  return (
    <div className="flex flex-col gap-[14px]">
      {error && <Notice tone="err">Could not load deployments: {error}</Notice>}

      {/* ---------- list ---------- */}
      <Card hover={false}>
        <div className="card-body" style={{ padding: '16px 18px' }}>
          <CardHeader title="Deployments" />
          {loading ? <div className="py-8 flex justify-center"><Spinner /></div> : deps.length === 0 ? (
            <div className="py-10 text-center text-white/30 text-xs">No deployments yet. Create one from the “New deployment” tab.</div>
          ) : (
            <div className="overflow-x-auto"><table className="w-full text-left border-collapse text-xs">
              <thead><tr className="th"><th className="py-2 px-2">Created</th><th className="py-2 px-2">Type</th><th className="py-2 px-2">What</th>
                <th className="py-2 px-2">PCs</th><th className="py-2 px-2">Status</th><th className="py-2 px-2" style={{ width: 150 }}>Completion</th></tr></thead>
              <tbody>
                {deps.map((d) => {
                  const s = summarise(d, hosts.filter((h) => h.job_id === d.job_id));
                  const on = d.job_id === selectedJobId;
                  return (
                    <tr key={d.id} onClick={() => onSelect(d.job_id)} className="border-t cursor-pointer"
                      style={{ borderColor: 'rgba(255,255,255,0.05)', background: on ? 'rgba(23,201,124,0.06)' : 'transparent' }}>
                      <td className="py-2 px-2 text-white/60 whitespace-nowrap">{fmtTime(d.created_at)}</td>
                      <td className="py-2 px-2 text-white/80">{typeLabel(d)}{d.retry_of ? <span className="text-white/30"> · retry</span> : null}</td>
                      <td className="py-2 px-2 text-white font-medium max-w-[240px] truncate" title={title(d)}>{title(d)}</td>
                      <td className="py-2 px-2 text-white/70 font-mono">{s.total}</td>
                      <td className="py-2 px-2"><StatusChip kind="job" status={d.jobs?.status} /></td>
                      <td className="py-2 px-2"><ProgressBar value={s.completion} color={s.failed ? '#f0a020' : '#17c97c'} /></td>
                    </tr>
                  );
                })}
              </tbody>
            </table></div>
          )}
        </div>
      </Card>

      {/* ---------- detail ---------- */}
      {sel && (
        <Card hover={false}>
          <div className="card-body" style={{ padding: '16px 18px' }}>
            <div className="flex flex-wrap items-center gap-2 mb-4">
              <div>
                <div className="text-[13px] font-semibold text-white">{typeLabel(sel)} · {title(sel)}</div>
                <div className="text-[10.5px] text-white/35 font-mono mt-[2px]">
                  {sel.target_os} · {sel.artifact ? `${fmtBytes(sel.artifact.file_size)} · sha256 ${sel.artifact.sha256.slice(0, 12)}…` : 'no artifact'}
                  {sel.destination_path ? ` · → ${sel.destination_path}` : ''}
                </div>
              </div>
              <div className="flex-1" />
              <StatusChip kind="job" status={sel.jobs?.status} />
              {isActive && <button className="btn-ghost" onClick={() => { setActionErr(''); setConfirm('cancel'); }} disabled={sel.cancel_requested}>
                {sel.cancel_requested ? 'Cancelling…' : 'Cancel deployment'}</button>}
              {retryable?.length > 0 && (
                <button className="btn-accent" disabled={!artifactOk} title={artifactOk ? '' : 'The artifact has expired or was removed — upload it again'}
                  onClick={() => { setActionErr(''); setConfirm('retry'); }}>Retry failed / incomplete ({retryable.length})</button>
              )}
            </div>

            <div className="grid gap-2 mb-4" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(110px, 1fr))' }}>
              {[['Target PCs', sum.total, '#efefed'], ['Succeeded', sum.success, '#17c97c'], ['Failed', sum.failed, '#e05555'],
                ['Running', sum.running, '#4d9bff'], ['Completion', `${sum.completion}%`, '#efefed']].map(([k, v, c]) => (
                <div key={k} className="rounded-lg px-3 py-3" style={{ background: 'rgba(255,255,255,0.025)', border: '1px solid rgba(255,255,255,0.06)' }}>
                  <div className="text-[9.5px] uppercase tracking-wider text-white/30 font-bold">{k}</div>
                  <div className="text-xl font-bold mt-1" style={{ color: c }}>{v}</div>
                </div>
              ))}
            </div>

            {sel.jobs?.status === 'partial' && <div className="mb-3"><Notice>Partial success: some computers failed but the rest completed. Failed devices did not affect the others.</Notice></div>}

            <div className="overflow-x-auto"><table className="w-full text-left border-collapse text-xs">
              <thead><tr className="th"><th className="py-2 px-2">Hostname</th><th className="py-2 px-2">IP</th><th className="py-2 px-2">OS</th>
                <th className="py-2 px-2">Status</th><th className="py-2 px-2" style={{ width: 150 }}>Progress</th><th className="py-2 px-2">Started</th>
                <th className="py-2 px-2">Completed</th><th className="py-2 px-2">Error</th><th className="py-2 px-2" /></tr></thead>
              <tbody>
                {sum.rows.map((r) => {
                  const dv = byHostname[r.hostname];
                  return (
                    <tr key={r.hostname} className="border-t" style={{ borderColor: 'rgba(255,255,255,0.05)' }}>
                      <td className="py-2 px-2 font-mono text-white">{r.hostname}</td>
                      <td className="py-2 px-2 font-mono text-white/60">{dv?.ip_address || '—'}</td>
                      <td className="py-2 px-2 capitalize text-white/60">{dv?.os_type || sel.target_os}</td>
                      <td className="py-2 px-2"><StatusChip status={r.status} /></td>
                      <td className="py-2 px-2">
                        <ProgressBar value={r.progress || 0} color={r.status === 'failed' ? '#e05555' : r.status === 'running' ? '#4d9bff' : '#17c97c'} />
                        <div className="text-[10px] text-white/30 mt-[3px] truncate" style={{ maxWidth: 150 }}>{r.phase || ''}</div>
                      </td>
                      <td className="py-2 px-2 text-white/50 whitespace-nowrap">{fmtTime(r.started_at)}</td>
                      <td className="py-2 px-2 text-white/50 whitespace-nowrap">{fmtTime(r.completed_at)}</td>
                      <td className="py-2 px-2 max-w-[260px] truncate" style={{ color: r.error_summary ? '#e05555' : undefined }} title={r.error_summary || ''}>{r.error_summary || ''}</td>
                      <td className="py-2 px-2 text-right"><button className="btn-ghost" style={{ padding: '3px 9px' }}
                        onClick={() => setLogFor({ jobId: sel.job_id, hostname: r.hostname })}>Log</button></td>
                    </tr>
                  );
                })}
              </tbody>
            </table></div>
          </div>
        </Card>
      )}

      {/* ---------- log drawer ---------- */}
      {logFor && (
        <div className="fixed top-0 right-0 bottom-0 z-40 flex flex-col p-4 gap-3 shadow-2xl"
          style={{ width: 'min(680px, 100vw)', background: '#101012', borderLeft: '1px solid rgba(255,255,255,0.1)' }} role="complementary" aria-label="Device log">
          <div className="flex items-center gap-2">
            <div className="text-[13px] font-semibold text-white font-mono">{logFor.hostname}</div>
            {log && <StatusChip status={log.status} />}
            {log?.status === 'running' && <Spinner size={12} />}
            <div className="flex-1" />
            <button className="btn-ghost" onClick={() => setLogFor(null)}>Close</button>
          </div>
          {log && <div className="text-[10.5px] text-white/35">exit code: {log.exit_code ?? '—'} · {log.phase || ''}</div>}
          <div className="flex-1 min-h-0">
            <TerminalOutput lines={logLines} height="calc(100vh - 130px)" title={`${logFor.hostname} — ansible output (secrets scrubbed)`} />
          </div>
        </div>
      )}

      {confirm === 'cancel' && (
        <Modal title="Cancel this deployment?" onClose={() => setConfirm(null)}
          footer={<><button className="btn-ghost" onClick={() => setConfirm(null)}>Keep running</button>
            <button className="btn-accent" style={{ background: '#e05555', color: '#fff' }} disabled={busy} onClick={doCancel}>{busy && <Spinner size={13} />} Cancel deployment</button></>}>
          <div className="text-xs text-white/70 leading-relaxed">
            Computers that have <b>not started</b> are cancelled. Computers <b>already executing</b> are allowed to finish — an installer is never killed mid-way, because that can leave software half-installed.
          </div>
          {actionErr && <div className="mt-3"><Notice tone="err">{actionErr}</Notice></div>}
        </Modal>
      )}
      {confirm === 'retry' && (
        <Modal title="Retry failed / incomplete computers" onClose={() => setConfirm(null)}
          footer={<><button className="btn-ghost" onClick={() => setConfirm(null)}>Cancel</button>
            <button className="btn-accent" disabled={busy} onClick={doRetry}>{busy && <Spinner size={13} color="#051a0e" />} Start new deployment on {retryable?.length}</button></>}>
          <div className="text-xs text-white/70 leading-relaxed mb-2">
            A <b>new</b> deployment with identical settings runs on only these computers; the original record is kept:
          </div>
          <div className="font-mono text-[11px] text-white/60 break-all mb-2">{retryable?.map((r) => r.hostname).join(', ')}</div>
          {sel?.reboot_after && <Notice tone="err">This deployment reboots computers after install.</Notice>}
          {actionErr && <div className="mt-3"><Notice tone="err">{actionErr}</Notice></div>}
        </Modal>
      )}
    </div>
  );
}
