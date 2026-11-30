// src/pages/Backups.jsx
//
// Versioned Backups (/backups): snapshot a PC's critical settings + chosen folders as an
// immutable version (v1, v2, v3 ...), compare any two versions, and push any version back
// to the same PC or onto another PC of the same OS family with one click.
// Talks to the FastAPI backend (port 8080) through src/api/backups.js.

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import PageShell from '../components/layout/PageShell';
import { Card, Chip, Input, Select, Spinner, TerminalOutput } from '../components/ui';
import { Modal, Notice, fmtTime } from '../components/deployments/shared';
import {
  listBackupDevices, getDefaults, listProfiles, saveProfile, createSnapshot,
  listVersions, getVersion, diffVersions, restoreVersion, jobStatus,
} from '../api/backups';

const ACCENT = '#a07ee8';

const HistoryIcon = ({ color = 'currentColor', size = 18 }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke={color} strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d="M3 12a9 9 0 1 0 3-6.7L3 8" /><polyline points="3 3 3 8 8 8" /><polyline points="12 7 12 12 15 14" />
  </svg>
);

const fmtBytes = (n) => {
  if (n == null) return '—';
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  let v = Number(n);
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i += 1; }
  return `${v.toFixed(v >= 10 || i === 0 ? 0 : 1)} ${u[i]}`;
};

const samePath = (a, b) => a.toLowerCase() === b.toLowerCase();

export default function Backups({ profile }) {
  const allowed = ['hod', 'lab_incharge'].includes(profile?.role);

  const [devices, setDevices] = useState([]);
  const [deviceId, setDeviceId] = useState('');
  const [error, setError] = useState('');
  const [defaults, setDefaults] = useState(null);

  // scope form
  const [bprofile, setBprofile] = useState(null);
  const [useDefaults, setUseDefaults] = useState(true);
  const [additions, setAdditions] = useState([]);
  const [includeSystem, setIncludeSystem] = useState(true);
  const [newPath, setNewPath] = useState('');
  const [newType, setNewType] = useState('folder');
  const [commit, setCommit] = useState('');
  const [force, setForce] = useState(false);

  const [versions, setVersions] = useState([]);
  const [vLoading, setVLoading] = useState(false);

  const [job, setJob] = useState(null);          // { id, title, status, lines }
  const [inspect, setInspect] = useState(null);  // version row
  const [restoreFor, setRestoreFor] = useState(null);

  const timer = useRef(null);
  const device = useMemo(() => devices.find((d) => d.id === deviceId), [devices, deviceId]);

  const stopPolling = () => { if (timer.current) { clearTimeout(timer.current); timer.current = null; } };
  useEffect(() => stopPolling, []);

  // ---------------------------------------------------------------- devices
  useEffect(() => {
    if (!allowed) return;
    listBackupDevices()
      .then((rows) => {
        setDevices(rows);
        if (rows.length) setDeviceId((cur) => cur || rows[0].id);
      })
      .catch((e) => setError(e.message));
  }, [allowed]);

  const loadVersions = useCallback(async (id) => {
    if (!id) return;
    setVLoading(true);
    try { setVersions(await listVersions(id)); } catch (e) { setError(e.message); } finally { setVLoading(false); }
  }, []);

  // device change -> defaults, profile, versions
  useEffect(() => {
    if (!device) return undefined;
    let live = true;
    setError('');
    setBprofile(null); setAdditions([]); setUseDefaults(true); setIncludeSystem(true);
    (async () => {
      try {
        const [d, profs] = await Promise.all([getDefaults(device.os_type), listProfiles(device.id)]);
        if (!live) return;
        setDefaults(d);
        const p = profs[0] || null;
        setBprofile(p);
        if (p) {
          setUseDefaults(p.use_defaults);
          setIncludeSystem(p.include_system_settings);
          setAdditions((p.custom_paths || []).filter((c) => !d.folders.some((f) => samePath(f.path, c.path))));
        }
      } catch (e) { if (live) setError(e.message); }
    })();
    loadVersions(device.id);
    return () => { live = false; };
  }, [device, loadVersions]);

  // ---------------------------------------------------------------- jobs
  const track = (id, title, onDone) => {
    stopPolling();
    setJob({ id, title, status: 'running', lines: [] });
    let next = 0;
    const tick = async () => {
      try {
        const s = await jobStatus(id, next);
        next = s.next;
        setJob((j) => j && { ...j, status: s.status, lines: [...j.lines, ...s.lines] });
        if (s.status === 'running') { timer.current = setTimeout(tick, 1200); } else { timer.current = null; onDone && onDone(s); }
      } catch (e) {
        setJob((j) => j && { ...j, status: 'failed', lines: [...j.lines, `ERROR: ${e.message}`] });
      }
    };
    tick();
  };

  const closeJob = () => { stopPolling(); setJob(null); };

  // ---------------------------------------------------------------- snapshot
  const addPath = () => {
    const path = newPath.trim();
    if (!path || additions.some((a) => samePath(a.path, path))) return;
    setAdditions((a) => [...a, { path, type: newType }]);
    setNewPath('');
  };

  const snapshot = async () => {
    if (!device) return;
    setError('');
    try {
      const saved = await saveProfile({
        profile_id: bprofile?.id || null,
        device_id: device.id,
        name: bprofile?.name || 'Default Critical System & Docs',
        custom_paths: additions,
        use_defaults: useDefaults,
        include_system_settings: includeSystem,
      });
      setBprofile(saved);
      const { job_id: jobId } = await createSnapshot(saved.id, commit.trim(), force);
      track(jobId, `Snapshot of ${device.hostname}`, () => { loadVersions(device.id); setCommit(''); });
    } catch (e) { setError(e.message); }
  };

  const noSelection = !useDefaults && additions.length === 0;

  // ---------------------------------------------------------------- render
  if (!allowed) {
    return (
      <PageShell title="Versioned Backups" domain="backups" icon={HistoryIcon} color={ACCENT}
        description="Version-controlled snapshots of system settings and folders">
        <Card hover={false}><div className="card-body"><Notice tone="err">Versioned backups are available to the HOD and Lab In-Charge roles only.</Notice></div></Card>
      </PageShell>
    );
  }

  return (
    <PageShell title="Versioned Backups" domain="backups" icon={HistoryIcon} color={ACCENT}
      description="Snapshot a PC's critical settings and folders as v1, v2, v3 … then compare versions or push any one to the same PC or another lab PC">
      {error && <Notice tone="err">{error}</Notice>}

      {/* ------------------------------------------------ scope + snapshot */}
      <Card hover={false}>
        <div className="card-body">
          <div className="sec-label mb-3">Scope &amp; snapshot</div>
          <div className="grid gap-3 md:grid-cols-2">
            <Select label="Device" value={deviceId} onChange={(e) => setDeviceId(e.target.value)}>
              {devices.map((d) => <option key={d.id} value={d.id}>{d.hostname} — {d.ip_address} ({d.os_type})</option>)}
            </Select>
            <Input label="Commit message" value={commit} maxLength={200}
              placeholder="Snapshot before update" onChange={(e) => setCommit(e.target.value)} />
          </div>

          {defaults && (
            <div className="mt-4 grid gap-3">
              <label className="flex items-start gap-2 text-[12px] text-white/80 cursor-pointer">
                <input type="checkbox" className="mt-[2px]" style={{ accentColor: ACCENT }}
                  checked={useDefaults} onChange={(e) => setUseDefaults(e.target.checked)} />
                <span>
                  Use Smart Critical Defaults <span className="text-white/35">(recommended — also used automatically when no paths are selected)</span>
                </span>
              </label>

              <div className={`grid gap-3 md:grid-cols-2 transition-opacity ${useDefaults ? '' : 'opacity-40'}`}>
                <div>
                  <div className="text-[10.5px] text-white/38 mb-1">Folders &amp; files — {defaults.label}</div>
                  <div className="flex flex-wrap gap-1.5">
                    {defaults.folders.map((f) => <span key={f.path} className="text-[10.5px] font-mono px-2 py-[2px] rounded-md bg-white/5 text-white/70">{f.path}</span>)}
                  </div>
                </div>
                <div>
                  <label className="flex items-center gap-2 text-[10.5px] text-white/38 mb-1 cursor-pointer">
                    <input type="checkbox" style={{ accentColor: ACCENT }} checked={includeSystem}
                      onChange={(e) => setIncludeSystem(e.target.checked)} />
                    System settings
                  </label>
                  <div className="flex flex-wrap gap-1.5">
                    {defaults.system_files.map((f) => <span key={f} className="text-[10.5px] font-mono px-2 py-[2px] rounded-md bg-white/5 text-white/70">{f}</span>)}
                    {defaults.system_exports.map((f) => <span key={f} className="text-[10.5px] px-2 py-[2px] rounded-md bg-white/5 text-white/55">{f}</span>)}
                  </div>
                </div>
              </div>

              <div>
                <div className="text-[10.5px] text-white/38 mb-1">Custom paths (added to the above)</div>
                <div className="flex gap-2 mb-2 flex-wrap">
                  <input className="inp flex-1 min-w-[220px] font-mono" value={newPath}
                    placeholder={device?.os_type === 'windows' ? 'C:\\Lab\\Projects  or  %USERPROFILE%\\Pictures' : '/var/www  or  ~/projects'}
                    onChange={(e) => setNewPath(e.target.value)} onKeyDown={(e) => e.key === 'Enter' && addPath()} />
                  <select className="inp" style={{ width: 110 }} value={newType} onChange={(e) => setNewType(e.target.value)}>
                    <option value="folder">Folder</option><option value="file">File</option>
                  </select>
                  <button className="btn-ghost" onClick={addPath} disabled={!newPath.trim()}>Add</button>
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {additions.map((a) => (
                    <span key={a.path} className="text-[10.5px] font-mono px-2 py-[2px] rounded-md flex items-center gap-1.5" style={{ background: `${ACCENT}22`, color: ACCENT }}>
                      {a.type === 'file' ? '📄' : '📁'} {a.path}
                      <button aria-label={`Remove ${a.path}`} className="opacity-60 hover:opacity-100" onClick={() => setAdditions((x) => x.filter((p) => p.path !== a.path))}>✕</button>
                    </span>
                  ))}
                </div>
                {noSelection && <div className="mt-2"><Notice tone="info">Nothing is selected, so the smart critical defaults will be used.</Notice></div>}
              </div>

              <div className="flex items-center gap-3 flex-wrap">
                <button className="btn-accent" onClick={snapshot} disabled={!device || !commit.trim() || job?.status === 'running'}>
                  Create Version Snapshot
                </button>
                <label className="flex items-center gap-2 text-[11px] text-white/45 cursor-pointer">
                  <input type="checkbox" style={{ accentColor: ACCENT }} checked={force} onChange={(e) => setForce(e.target.checked)} />
                  Store even if nothing changed since the last version
                </label>
              </div>
            </div>
          )}
        </div>
      </Card>

      {/* ------------------------------------------------ timeline */}
      <Card hover={false}>
        <div className="card-body">
          <div className="flex items-center justify-between mb-3">
            <div className="sec-label">Version history{device ? ` — ${device.hostname}` : ''}</div>
            {vLoading && <Spinner size={13} />}
          </div>
          {!vLoading && versions.length === 0 && (
            <div className="text-[11.5px] text-white/35 py-4">No snapshots yet for this PC. Create v1 above.</div>
          )}
          <div className="grid gap-2">
            {versions.map((v) => (
              <div key={v.id} className="flex items-center gap-3 rounded-lg px-3 py-2.5 flex-wrap" style={{ background: 'rgba(255,255,255,0.03)', borderLeft: `2px solid ${v.is_latest ? ACCENT : 'rgba(255,255,255,0.08)'}` }}>
                <div className="flex items-center gap-1.5 w-[110px] shrink-0">
                  <span className="text-[12px] font-bold font-mono" style={{ color: ACCENT }}>{v.tag}</span>
                  {v.is_latest && <Chip variant="purple">Latest</Chip>}
                </div>
                <div className="flex-1 min-w-[200px]">
                  <div className="text-[12.5px] text-white truncate">{v.commit_message}</div>
                  <div className="text-[10.5px] text-white/35">
                    {fmtTime(v.created_at)} · {fmtBytes(v.size_bytes)} · {v.file_count} files ·{' '}
                    <span className="font-mono">#{v.short_hash}</span>
                    {versions.some((o) => o.profile_id !== v.profile_id) && <> · {v.profile_name}</>}
                  </div>
                </div>
                <div className="flex gap-2">
                  <button className="btn-ghost" onClick={() => setInspect(v)}>Inspect / Diff</button>
                  <button className="btn-accent" onClick={() => setRestoreFor(v)}>Restore / Push</button>
                </div>
              </div>
            ))}
          </div>
        </div>
      </Card>

      {inspect && <InspectModal version={inspect} versions={versions} onClose={() => setInspect(null)} />}

      {restoreFor && (
        <RestoreModal version={restoreFor} devices={devices} onClose={() => { setRestoreFor(null); }}
          onStarted={(jobId, target) => {
            setRestoreFor(null);
            track(jobId, `Restore ${restoreFor.tag} → ${target.hostname}`, () => {});
          }} />
      )}

      {job && (
        <Modal title={job.title} width="max-w-3xl" onClose={closeJob}
          footer={<button className="btn-ghost" onClick={closeJob}>{job.status === 'running' ? 'Hide (keeps running)' : 'Close'}</button>}>
          <div className="flex items-center gap-2 mb-3">
            <Chip variant={job.status === 'completed' ? 'ok' : job.status === 'failed' ? 'err' : 'run'}>{job.status}</Chip>
            {job.status === 'running' && <Spinner size={13} />}
          </div>
          <TerminalOutput lines={job.lines} height={320} title="ansible-playbook" />
        </Modal>
      )}
    </PageShell>
  );
}

// ---------------------------------------------------------------- inspect / diff
function InspectModal({ version, versions, onClose }) {
  const siblings = versions.filter((v) => v.profile_id === version.profile_id && v.id !== version.id)
    .sort((a, b) => b.version_number - a.version_number);
  const previous = siblings.find((v) => v.version_number < version.version_number) || siblings[0];
  const [tab, setTab] = useState(previous ? 'diff' : 'files');
  const [detail, setDetail] = useState(null);
  const [baseId, setBaseId] = useState(previous?.id || '');
  const [diff, setDiff] = useState(null);
  const [err, setErr] = useState('');

  useEffect(() => { getVersion(version.id).then(setDetail).catch((e) => setErr(e.message)); }, [version.id]);
  useEffect(() => {
    setDiff(null);
    if (!baseId) return;
    diffVersions(baseId, version.id).then(setDiff).catch((e) => setErr(e.message));
  }, [baseId, version.id]);

  const entries = useMemo(() => Object.entries(detail?.manifest || {}).sort(([a], [b]) => a.localeCompare(b)), [detail]);
  const groups = [['system_setting', 'System settings'], ['folder', 'Folders'], ['file', 'Files']];

  return (
    <Modal title={`${version.tag} — ${version.commit_message}`} width="max-w-3xl" onClose={onClose}
      footer={<button className="btn-ghost" onClick={onClose}>Close</button>}>
      {err && <Notice tone="err">{err}</Notice>}
      <div className="flex gap-2 mb-3">
        {[['diff', 'Diff'], ['files', `Contents${detail ? ` (${entries.length})` : ''}`]].map(([k, label]) => (
          <button key={k} className={tab === k ? 'btn-accent' : 'btn-ghost'} onClick={() => setTab(k)}>{label}</button>
        ))}
      </div>

      {tab === 'diff' && (
        <>
          <Select label={`Compare ${version.tag} against`} value={baseId} onChange={(e) => setBaseId(e.target.value)}>
            <option value="">— choose a version —</option>
            {siblings.map((v) => <option key={v.id} value={v.id}>{v.tag} — {v.commit_message}</option>)}
          </Select>
          {!baseId && <div className="text-[11.5px] text-white/35 mt-3">Pick another version to see what changed.</div>}
          {baseId && !diff && <div className="py-6 flex justify-center"><Spinner /></div>}
          {diff && (
            <div className="mt-3 grid gap-3">
              <div className="flex gap-2 flex-wrap">
                <Chip variant="ok">+ {diff.summary.added} added</Chip>
                <Chip variant="warn">~ {diff.summary.modified} modified</Chip>
                <Chip variant="err">− {diff.summary.removed} removed</Chip>
                <span className="text-[10.5px] text-white/35 self-center">{diff.summary.unchanged} unchanged · {diff.base.tag} → {diff.compare.tag}</span>
              </div>
              {[['added', '+', '#17c97c', 'Added'], ['modified', '~', '#f0a020', 'Modified'], ['removed', '−', '#e05555', 'Removed']].map(([key, sign, color, label]) =>
                diff[key].length > 0 && (
                  <div key={key}>
                    <div className="text-[10.5px] font-semibold mb-1" style={{ color }}>{label}</div>
                    <div className="rounded-md overflow-hidden" style={{ background: 'rgba(0,0,0,0.25)' }}>
                      {diff[key].map((f) => (
                        <div key={f.archive_path} className="flex gap-2 px-3 py-1 text-[11px] font-mono" style={{ borderLeft: `2px solid ${color}` }}>
                          <span style={{ color }}>{sign}</span>
                          <span className="flex-1 break-all text-white/80">{f.path}</span>
                          <span className="text-white/35 shrink-0">
                            {key === 'modified' ? `${fmtBytes(f.old_size)} → ${fmtBytes(f.size)}` : fmtBytes(f.size)}
                          </span>
                        </div>
                      ))}
                    </div>
                  </div>
                ))}
              {diff.summary.added + diff.summary.modified + diff.summary.removed === 0 && (
                <Notice tone="info">These two versions are identical.</Notice>
              )}
            </div>
          )}
        </>
      )}

      {tab === 'files' && (
        !detail ? <div className="py-6 flex justify-center"><Spinner /></div> : (
          <div className="grid gap-3">
            {groups.map(([cat, label]) => {
              const rows = entries.filter(([, e]) => e.category === cat);
              if (!rows.length) return null;
              return (
                <div key={cat}>
                  <div className="text-[10.5px] font-semibold text-white/50 mb-1">{label} ({rows.length})</div>
                  <div className="rounded-md overflow-y-auto" style={{ background: 'rgba(0,0,0,0.25)', maxHeight: 220 }}>
                    {rows.map(([path, e]) => (
                      <div key={path} className="flex gap-2 px-3 py-1 text-[11px] font-mono">
                        <span className="flex-1 break-all text-white/75">{e.dest || path}</span>
                        <span className="text-white/30 shrink-0">#{(e.sha256 || '').slice(0, 7)}</span>
                        <span className="text-white/35 shrink-0 w-[64px] text-right">{fmtBytes(e.size)}</span>
                      </div>
                    ))}
                  </div>
                </div>
              );
            })}
          </div>
        )
      )}
    </Modal>
  );
}

// ---------------------------------------------------------------- restore / push
function RestoreModal({ version, devices, onClose, onStarted }) {
  const targets = devices.filter((d) => d.os_type === version.os_family);
  const [targetId, setTargetId] = useState(targets.find((d) => d.id === version.device_id)?.id || targets[0]?.id || '');
  const [what, setWhat] = useState('both');
  const [machineSpecific, setMachineSpecific] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');
  const target = targets.find((d) => d.id === targetId);
  const cloning = target && target.id !== version.device_id;

  const deploy = async () => {
    setBusy(true); setErr('');
    try {
      const { job_id: jobId } = await restoreVersion({
        version_id: version.id,
        target_device_id: targetId,
        restore_files: what !== 'settings',
        restore_system_settings: what !== 'files',
        include_machine_specific: machineSpecific,
      });
      onStarted(jobId, target);
    } catch (e) { setErr(e.message); setBusy(false); }
  };

  return (
    <Modal title={`Push ${version.tag} to a PC`} onClose={onClose}
      footer={(
        <>
          <button className="btn-ghost" onClick={onClose}>Cancel</button>
          <button className="btn-accent" onClick={deploy} disabled={busy || !target}>
            {busy ? 'Starting…' : 'Deploy Version to Target PC'}
          </button>
        </>
      )}>
      <div className="grid gap-3">
        <div className="text-[11.5px] text-white/60">“{version.commit_message}” · {version.file_count} files · {fmtBytes(version.size_bytes)}</div>
        <Select label={`Target PC (${version.os_family} only)`} value={targetId} onChange={(e) => setTargetId(e.target.value)}>
          {targets.map((d) => (
            <option key={d.id} value={d.id}>{d.hostname} — {d.ip_address}{d.id === version.device_id ? ' (same PC)' : ''}</option>
          ))}
        </Select>
        <div>
          <div className="text-[10.5px] text-white/38 mb-1">What to push</div>
          {[['both', 'Both — files/folders and system settings'], ['files', 'Files / folders only'], ['settings', 'System settings only']].map(([k, label]) => (
            <label key={k} className="flex items-center gap-2 text-[12px] text-white/80 py-0.5 cursor-pointer">
              <input type="radio" name="what" style={{ accentColor: ACCENT }} checked={what === k} onChange={() => setWhat(k)} />{label}
            </label>
          ))}
        </div>
        {cloning && version.os_family === 'linux' && (
          <label className="flex items-start gap-2 text-[11.5px] text-white/60 cursor-pointer">
            <input type="checkbox" className="mt-[2px]" style={{ accentColor: ACCENT }} checked={machineSpecific} onChange={(e) => setMachineSpecific(e.target.checked)} />
            <span>Also push machine-specific files (<span className="font-mono">/etc/fstab</span>, <span className="font-mono">/etc/netplan</span>). Off by default when cloning: wrong disk UUIDs or network settings can stop another PC from booting or being reachable.</span>
          </label>
        )}
        <Notice tone="warn">
          Matching files on {target?.hostname || 'the target'} will be overwritten. A pre-restore checkpoint of every file that is replaced is saved on the target first,
          and the archive’s SHA-256 is verified before anything is pushed.
        </Notice>
        {err && <Notice tone="err">{err}</Notice>}
      </div>
    </Modal>
  );
}
