import React, { useState, useEffect, useCallback } from 'react';
import { motion, AnimatePresence } from 'framer-motion';
import PageShell from '../components/layout/PageShell';
import { MeshTexture, CardHeader, Input, Spinner, Toggle } from '../components/ui';
import { supabase } from '../api/client';

const BACKEND_URL = import.meta.env.VITE_BACKEND_URL || 'http://localhost:8000';

function readSession(key, fallback) {
  try {
    const raw = sessionStorage.getItem(key);
    return raw ? JSON.parse(raw) : fallback;
  } catch {
    return fallback;
  }
}

function writeSession(key, value) {
  try {
    sessionStorage.setItem(key, JSON.stringify(value));
  } catch {
    // Ignore storage errors
  }
}

function StatusPill({ status }) {
  const cleaned = String(status || '').trim().toLowerCase();
  const displayStatus = cleaned || 'unknown';

  let label = displayStatus.toUpperCase();
  let fg = '#93c5fd';
  let bg = 'rgba(59, 130, 246, 0.2)';
  let border = 'rgba(96, 165, 250, 0.55)';

  if (displayStatus === 'completed' || displayStatus === 'success' || displayStatus === 'online') {
    fg = '#34d399';
    bg = 'rgba(16, 185, 129, 0.2)';
    border = 'rgba(52, 211, 153, 0.55)';
  } else if (displayStatus === 'queued_offline' || displayStatus === 'partial') {
    label = displayStatus === 'queued_offline' ? 'QUEUED OFFLINE' : 'PARTIAL';
    fg = '#fbbf24';
    bg = 'rgba(245, 158, 11, 0.22)';
    border = 'rgba(251, 191, 36, 0.55)';
  } else if (displayStatus === 'failed' || displayStatus === 'error' || displayStatus === 'offline') {
    fg = '#f87171';
    bg = 'rgba(239, 68, 68, 0.22)';
    border = 'rgba(248, 113, 113, 0.55)';
  } else if (displayStatus === 'running') {
    fg = '#38bdf8';
    bg = 'rgba(14, 165, 233, 0.22)';
    border = 'rgba(56, 189, 248, 0.55)';
  } else if (displayStatus === 'unknown') {
    fg = '#d1d5db';
    bg = 'rgba(156, 163, 175, 0.16)';
    border = 'rgba(156, 163, 175, 0.4)';
  }

  return (
    <span
      style={{
        display: 'inline-flex',
        alignItems: 'center',
        padding: '2px 8px',
        borderRadius: 999,
        fontSize: 10,
        fontWeight: 700,
        fontFamily: 'monospace',
        letterSpacing: '0.04em',
        color: fg,
        backgroundColor: bg,
        border: `1px solid ${border}`,
        whiteSpace: 'nowrap',
      }}
    >
      {label}
    </span>
  );
}

function normalizeOutputText(raw) {
  return String(raw || '')
    .replace(/\\r\\n/g, '\n')
    .replace(/\\n/g, '\n')
    .replace(/\\t/g, ' ')
    .replace(/\\"/g, '"')
    .replace(/\r/g, '');
}

function parseKvLine(kvText) {
  const obj = {};
  const parts = String(kvText || '').trim().split(/\s+/);
  for (const part of parts) {
    const eqIdx = part.indexOf('=');
    if (eqIdx > 0) {
      const k = part.slice(0, eqIdx).trim();
      const v = part.slice(eqIdx + 1).trim();
      obj[k] = Number.isNaN(Number(v)) ? v : Number(v);
    }
  }
  return obj;
}

function parseMemoryMetrics(text) {
  const out = {};
  if (!text) return out;
  const clean = normalizeOutputText(text);

  const winMatch = clean.match(
    /TotalPhys_MB\s+FreePhys_MB[\s\S]*?^\s*([0-9]+(?:\.[0-9]+)?)\s+([0-9]+(?:\.[0-9]+)?)\s*$/mi
  );
  if (winMatch) {
    const totalMb = parseFloat(winMatch[1]);
    const freeMb = parseFloat(winMatch[2]);
    if (totalMb > 0) {
      const usedMb = Math.round(totalMb - freeMb);
      const usedPct = (((totalMb - freeMb) / totalMb) * 100).toFixed(1);
      out.ram_used = `${usedPct}% (${usedMb}/${Math.round(totalMb)} MB)`;
      out.ram_free_mb = `${Math.round(freeMb)} MB`;
    }
  }

  const linMatch = clean.match(/^Mem:\s+([0-9]+)\s+([0-9]+)/m);
  if (linMatch && !out.ram_used) {
    const totalMb = parseFloat(linMatch[1]);
    const usedMb = parseFloat(linMatch[2]);
    if (totalMb > 0) {
      const usedPct = ((usedMb / totalMb) * 100).toFixed(1);
      out.ram_used = `${usedPct}% (${usedMb}/${totalMb} MB)`;
    }
  }

  return out;
}

function parseDiskMetrics(text) {
  const out = {};
  if (!text) return out;

  const clean = normalizeOutputText(text).replace(
    /^(\s*[A-Z])\s*\n\s*([0-9]+(?:\.[0-9]+)?)\s+([0-9]+(?:\.[0-9]+)?)\s*$/gm,
    '$1 $2 $3'
  );
  const lines = clean.split('\n');

  for (const line of lines) {
    const trimmed = line.trim();
    if (!trimmed) continue;

    let m = trimmed.match(/^([A-Z])\s+([0-9]+(?:\.[0-9]+)?)\s+([0-9]+(?:\.[0-9]+)?)$/);
    if (!m) {
      const mNamed = trimmed.match(/^([A-Z])\s+(.+?)\s+([0-9]+(?:\.[0-9]+)?)\s+([0-9]+(?:\.[0-9]+)?)$/);
      if (mNamed) {
        m = [mNamed[0], mNamed[1], mNamed[3], mNamed[4]];
      }
    }

    if (m) {
      const drive = m[1].trim();
      const sizeGb = parseFloat(m[2]);
      const freeGb = parseFloat(m[3]);
      if (sizeGb > 0 && freeGb <= sizeGb) {
        const usedGb = sizeGb - freeGb;
        const usedPct = ((usedGb / sizeGb) * 100).toFixed(1);
        out[`disk_${drive}`] = `${usedPct}% used (${usedGb.toFixed(1)}/${sizeGb.toFixed(1)} GB, ${freeGb.toFixed(2)} GB free)`;
      }
    }
  }

  const rootMatch = clean.match(/(\S+)\s+\S+\s+\S+\s+\S+\s+([0-9]+%)\s+\/\s*$/m);
  if (rootMatch) {
    out.disk_root = `${rootMatch[2]} (${rootMatch[1]})`;
  }

  return out;
}

function parseProcessList(text) {
  if (!text) return [];
  const clean = normalizeOutputText(text);
  const procs = [];
  const regex =
    /\{\s*"CPU"\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*,\s*"Id"\s*:\s*([0-9]+)\s*,\s*"Name"\s*:\s*"([^"]+)"\s*,\s*"WorkingSet"\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*\}/g;

  let m;
  while ((m = regex.exec(clean)) !== null) {
    const cpuSec = Number(m[1]);
    const pid = Number(m[2]);
    const name = m[3];
    const wsBytes = Number(m[4]);
    const wsMb = (wsBytes / (1024 * 1024)).toFixed(1);
    procs.push({ pid, name, cpuSec, wsMb });
  }

  return procs;
}

function safeParseJsonBlock(rawJsonStr) {
  try {
    return JSON.parse(rawJsonStr);
  } catch {
    const sanitized = rawJsonStr.replace(/[\u0000-\u001F]+/g, ' ');
    try {
      return JSON.parse(sanitized);
    } catch {
      return null;
    }
  }
}

function extractStructuredHostRecords(rawOutput, fallbackHost = 'win_test') {
  if (!rawOutput) return [];

  const text = String(rawOutput);
  const sections = text.split(/(?====\s+[^\n]+\s+===)/g).filter(Boolean);
  const records = [];

  for (const section of sections.length > 0 ? sections : [text]) {
    const headerMatch = section.match(/^===\s+([^\s\[]+)(?:\s+\[([^\]]+)\])?\s+===/);
    const sectionHost = headerMatch ? headerMatch[1].trim() : fallbackHost;
    const headerStatus = headerMatch && headerMatch[2] ? headerMatch[2].trim() : null;

    let parsedObj = null;
    let depth = 0;
    let startIdx = -1;
    let inString = false;
    let escaped = false;

    for (let i = 0; i < section.length; i++) {
      const ch = section[i];
      if (escaped) {
        escaped = false;
        continue;
      }
      if (ch === '\\' && inString) {
        escaped = true;
        continue;
      }
      if (ch === '"') {
        inString = !inString;
        continue;
      }
      if (inString) continue;

      if (ch === '{') {
        if (depth === 0) startIdx = i;
        depth += 1;
      } else if (ch === '}') {
        depth -= 1;
        if (depth === 0 && startIdx !== -1) {
          const obj = safeParseJsonBlock(section.slice(startIdx, i + 1));
          if (obj && typeof obj === 'object') {
            parsedObj = obj;
            break;
          }
          startIdx = -1;
        }
      }
    }

    const combinedText = parsedObj
      ? [
          typeof parsedObj.stdout === 'string' ? parsedObj.stdout : '',
          typeof parsedObj.memory === 'string' ? parsedObj.memory : '',
          typeof parsedObj.disk === 'string' ? parsedObj.disk : '',
          section,
        ].join('\n')
      : section;

    const telemetryMatch = combinedText.match(/SYNTRIX_TELEMETRY\b([^\n\r"\\]*)/i);
    const telemetryKv = telemetryMatch ? parseKvLine(telemetryMatch[1]) : {};
    const uptimeMatch = combinedText.match(/Uptime:\s*([^\n\r"\\]+)/i);
    const memParsed = parseMemoryMetrics(combinedText);
    const diskParsed = parseDiskMetrics(combinedText);
    const processes = parseProcessList(combinedText);

    const baseMetrics = {
      ...telemetryKv,
      ...memParsed,
      ...diskParsed,
      ...(uptimeMatch ? { uptime: uptimeMatch[1].trim() } : {}),
    };

    if (parsedObj && parsedObj.hosts && typeof parsedObj.hosts === 'object') {
      for (const [hName, hVal] of Object.entries(parsedObj.hosts)) {
        const hObj = hVal && typeof hVal === 'object' ? hVal : {};
        records.push({
          hostname: telemetryKv.host || hName,
          status: hObj.status || headerStatus || (parsedObj.success === false ? 'failed' : 'online'),
          users: Array.isArray(hObj.users) ? hObj.users : null,
          processes,
          rawSection: normalizeOutputText(section).trim(),
          metrics: {
            ...baseMetrics,
            ...(hObj.cpu_percent !== undefined ? { cpu_percent: hObj.cpu_percent } : {}),
            ...(hObj.ram_percent !== undefined ? { ram_percent: hObj.ram_percent } : {}),
            ...(hObj.disk_percent !== undefined ? { disk_percent: hObj.disk_percent } : {}),
          },
        });
      }
    } else if (parsedObj || Object.keys(baseMetrics).length > 0 || processes.length > 0 || headerMatch) {
      records.push({
        hostname: telemetryKv.host || sectionHost,
        status: headerStatus || (parsedObj && parsedObj.success === false ? 'failed' : 'online'),
        users: parsedObj && Array.isArray(parsedObj.users) ? parsedObj.users : null,
        processes,
        rawSection: normalizeOutputText(section).trim(),
        metrics: baseMetrics,
      });
    }
  }

  return records;
}

function StructuredResultCards({ domain, action, rawOutput, fallbackHost }) {
  const records = extractStructuredHostRecords(rawOutput, fallbackHost);

  if (records.length === 0) {
    return (
      <div className="flex flex-col gap-2">
        <div className="p-2.5 rounded-lg bg-amber-500/10 border border-amber-400/30 font-mono text-[11px] text-amber-200">
          Could not parse structured vitals/metrics — showing raw console output:
        </div>
        <pre className="p-3 rounded-lg bg-black/45 border border-white/10 font-mono text-[10.5px] text-white/75 max-h-64 overflow-auto whitespace-pre-wrap break-words m-0">
          {rawOutput ? normalizeOutputText(rawOutput) : 'No result data yet.'}
        </pre>
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-3">
      <div className="grid gap-2.5" style={{ gridTemplateColumns: 'repeat(auto-fill, minmax(260px, 1fr))' }}>
        {records.map((rec, idx) => {
          const metricEntries = Object.entries(rec.metrics || {}).filter(([k]) => k !== 'host');
          const hasProcs = Array.isArray(rec.processes) && rec.processes.length > 0;
          const hasMetricsOrUsers =
            metricEntries.length > 0 || (Array.isArray(rec.users) && rec.users.length > 0);

          return (
            <div
              key={`${rec.hostname}-${idx}`}
              className="p-3 rounded-lg bg-black/35 border border-white/10 flex flex-col gap-2 text-xs"
            >
              <div className="flex items-center justify-between gap-2">
                <span className="font-mono font-semibold text-white">{rec.hostname}</span>
                <StatusPill status={rec.status || 'online'} />
              </div>

              {(domain === 'user' || action === 'list' || rec.users !== null) && (
                <div>
                  <div className="text-[10.5px] font-mono text-white/45 mb-1">Users</div>
                  {rec.users && rec.users.length > 0 ? (
                    <div className="flex flex-wrap gap-1">
                      {rec.users.map((u) => (
                        <span
                          key={u}
                          className="px-2 py-0.5 rounded bg-blue-500/15 border border-blue-400/30 text-[11px] font-mono text-blue-200"
                        >
                          {u}
                        </span>
                      ))}
                    </div>
                  ) : (
                    <span className="text-[11px] font-mono text-white/40">None</span>
                  )}
                </div>
              )}

              {metricEntries.length > 0 && (
                <div className="flex flex-col gap-1 font-mono text-[11px] pt-1 border-t border-white/5">
                  {metricEntries.map(([k, v]) => (
                    <div key={k} className="flex items-center justify-between gap-2">
                      <span className="text-white/45">{k}</span>
                      <span className="text-emerald-300 font-semibold text-right">
                        {typeof v === 'number' && ['cpu', 'ram', 'disk'].some((p) => k.startsWith(p))
                          ? `${v}%`
                          : String(v)}
                      </span>
                    </div>
                  ))}
                </div>
              )}

              {hasProcs && (
                <div className="pt-1 border-t border-white/5 overflow-x-auto">
                  <div className="text-[10.5px] font-mono text-white/45 mb-1">
                    Processes ({rec.processes.length})
                  </div>
                  <table className="w-full text-left border-collapse font-mono text-[10.5px]">
                    <thead>
                      <tr className="text-white/45 border-b border-white/10">
                        <th className="py-1 pr-2">PID</th>
                        <th className="py-1 pr-2">Name</th>
                        <th className="py-1 pr-2">CPU(s)</th>
                        <th className="py-1">Mem</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-white/5">
                      {rec.processes.map((p) => (
                        <tr key={`${p.pid}-${p.name}`}>
                          <td className="py-1 pr-2 text-white/60">{p.pid}</td>
                          <td className="py-1 pr-2 text-white font-semibold">{p.name}</td>
                          <td className="py-1 pr-2 text-emerald-300">{p.cpuSec}s</td>
                          <td className="py-1 text-blue-300">{p.wsMb} MB</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}

              {!hasMetricsOrUsers && !hasProcs && (
                <div className="pt-1 border-t border-white/5">
                  <div className="text-[10px] font-mono text-amber-300/80 mb-1">
                    No vitals/metrics parsed — raw log:
                  </div>
                  <pre className="p-2 rounded bg-black/50 border border-white/10 font-mono text-[10px] text-white/70 max-h-40 overflow-auto whitespace-pre-wrap break-words m-0">
                    {rec.rawSection || normalizeOutputText(rawOutput)}
                  </pre>
                </div>
              )}
            </div>
          );
        })}
      </div>

      {rawOutput && (
        <details className="rounded-lg border border-white/10 bg-black/35">
          <summary className="px-3 py-2 text-[11px] font-mono text-white/60 cursor-pointer select-none">
            Raw Console Log
          </summary>
          <pre className="px-3 pb-3 pt-1 font-mono text-[10.5px] text-white/70 max-h-60 overflow-auto whitespace-pre-wrap break-words m-0">
            {normalizeOutputText(rawOutput)}
          </pre>
        </details>
      )}
    </div>
  );
}

function useTargetDeviceSelector(storageKey) {
  const saved = readSession(storageKey, { selectedHosts: [], groupFilter: 'ALL' });
  const [devices, setDevices] = useState([]);
  const [selectedHosts, setSelectedHosts] = useState(saved.selectedHosts || []);
  const [groupFilter, setGroupFilter] = useState(saved.groupFilter || 'ALL');

  const refreshDevices = useCallback(async () => {
    const { data, error } = await supabase
      .from('devices')
      .select('id, hostname, ip_address, os_type, is_online, lab_id, groups')
      .order('hostname');
    if (!error && data) {
      setDevices(data);
    }
  }, []);

  useEffect(() => {
    refreshDevices();
    const t = setInterval(refreshDevices, 15000);
    return () => clearInterval(t);
  }, [refreshDevices]);

  useEffect(() => {
    writeSession(storageKey, { selectedHosts, groupFilter });
  }, [storageKey, selectedHosts, groupFilter]);

  const groups = ['ALL', ...new Set(devices.flatMap((d) => d.groups || []))];
  const visibleDevices = devices.filter(
    (d) => groupFilter === 'ALL' || (Array.isArray(d.groups) && d.groups.includes(groupFilter))
  );

  function toggleHost(hostname) {
    setSelectedHosts((prev) =>
      prev.includes(hostname) ? prev.filter((h) => h !== hostname) : [...prev, hostname]
    );
  }

  function selectVisibleOnline() {
    const onlineNames = visibleDevices.filter((d) => d.is_online).map((d) => d.hostname);
    setSelectedHosts((prev) => Array.from(new Set([...prev, ...onlineNames])));
  }

  function selectVisibleAll() {
    const names = visibleDevices.map((d) => d.hostname);
    setSelectedHosts((prev) => Array.from(new Set([...prev, ...names])));
  }

  function clearSelection() {
    setSelectedHosts([]);
  }

  return {
    devices,
    visibleDevices,
    groups,
    groupFilter,
    setGroupFilter,
    selectedHosts,
    toggleHost,
    selectVisibleOnline,
    selectVisibleAll,
    clearSelection,
  };
}

function CompactGroupedDeviceBar({
  visibleDevices,
  groups,
  groupFilter,
  setGroupFilter,
  selectedHosts,
  toggleHost,
  selectVisibleOnline,
  selectVisibleAll,
  clearSelection,
}) {
  return (
    <div className="card">
      <div className="card-body py-2.5 px-3.5 flex flex-col gap-2">
        <div className="flex items-center justify-between flex-wrap gap-2">
          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-[11px] font-mono text-white/50">Group:</span>
            <select
              value={groupFilter}
              onChange={(e) => setGroupFilter(e.target.value)}
              className="bg-black/40 border border-white/15 rounded-md px-2.5 py-1 text-xs font-mono text-white outline-none"
            >
              {groups.map((g) => (
                <option key={g} value={g} style={{ background: '#141519' }}>
                  {g}
                </option>
              ))}
            </select>
            <span className="text-[11px] font-mono text-white/60">
              Selected: <strong className="text-white">{selectedHosts.length}</strong>
            </span>
          </div>

          <div className="flex items-center gap-1.5 flex-wrap">
            <button type="button" onClick={selectVisibleOnline} className="btn-ghost text-[11px] px-2 py-1">
              + Online in Group
            </button>
            <button type="button" onClick={selectVisibleAll} className="btn-ghost text-[11px] px-2 py-1">
              + All in Group
            </button>
            <button type="button" onClick={clearSelection} className="btn-ghost text-[11px] px-2 py-1">
              Clear
            </button>
          </div>
        </div>

        <div className="flex items-center gap-1.5 flex-wrap max-h-20 overflow-y-auto">
          {visibleDevices.map((d) => {
            const active = selectedHosts.includes(d.hostname);
            const online = Boolean(d.is_online);
            return (
              <button
                key={d.id || d.hostname}
                type="button"
                onClick={() => toggleHost(d.hostname)}
                className={`px-2 py-1 rounded-md border text-[11px] font-mono flex items-center gap-1.5 cursor-pointer transition-colors ${
                  active
                    ? 'bg-blue-500/20 border-blue-400/60 text-white'
                    : 'bg-black/30 border-white/10 text-white/65 hover:bg-white/[0.04]'
                }`}
              >
                <span className={`w-1.5 h-1.5 rounded-full ${online ? 'bg-emerald-400' : 'bg-amber-400'}`} />
                <span>{d.hostname}</span>
              </button>
            );
          })}
        </div>
      </div>
    </div>
  );
}

async function submitJobToSupabase({ domain, action, selectedHosts, params = {}, allDevices = [] }) {
  if (!selectedHosts || selectedHosts.length === 0) {
    throw new Error('Select at least one target device first.');
  }

  const targetCsv = selectedHosts.join(',');
  const matchedLabs = Array.from(
    new Set(
      allDevices
        .filter((d) => selectedHosts.includes(d.hostname) && d.lab_id)
        .map((d) => d.lab_id)
    )
  );

  const row = {
    domain,
    action,
    target: targetCsv,
    params: { ...params, target: targetCsv },
    status: 'pending',
  };
  if (matchedLabs.length === 1) {
    row.target_lab = matchedLabs[0];
  }

  const { data, error } = await supabase
    .from('jobs')
    .insert(row)
    .select()
    .single();

  if (error) throw new Error(error.message);

  try {
    await fetch(`${BACKEND_URL}/sync-now`, { method: 'POST' });
  } catch {
    // Poller picks up pending rows automatically
  }

  return data;
}

function DomainJobMonitor({ domain, selectedJobId, onSelectJob }) {
  const [jobs, setJobs] = useState([]);
  const [hostStatuses, setHostStatuses] = useState([]);
  const [loading, setLoading] = useState(true);

  const loadJobs = useCallback(async () => {
    try {
      let query = supabase
        .from('jobs')
        .select('*')
        .order('created_at', { ascending: false })
        .limit(25);

      if (domain) {
        query = query.eq('domain', domain);
      }

      const { data: jobRows } = await query;
      const list = jobRows || [];
      setJobs(list);

      const activeId = selectedJobId || list[0]?.id;
      if (activeId) {
        if (!selectedJobId && onSelectJob) onSelectJob(activeId);
        const { data: hostRows } = await supabase
          .from('job_host_status')
          .select('*')
          .eq('job_id', activeId)
          .order('hostname');
        setHostStatuses(hostRows || []);
      } else {
        setHostStatuses([]);
      }
    } finally {
      setLoading(false);
    }
  }, [domain, selectedJobId, onSelectJob]);

  useEffect(() => {
    loadJobs();
    const t = setInterval(loadJobs, 4000);
    return () => clearInterval(t);
  }, [loadJobs]);

  const activeJob = jobs.find((j) => j.id === selectedJobId) || jobs[0];

  if (loading && jobs.length === 0) {
    return (
      <div className="py-10 flex justify-center">
        <Spinner />
      </div>
    );
  }

  return (
    <div className="grid gap-[12px]" style={{ gridTemplateColumns: '1fr 1.5fr' }}>
      <div className="card">
        <div className="card-body flex flex-col gap-2">
          <CardHeader title="Queued & Executed Jobs" />
          {jobs.length === 0 ? (
            <div className="py-8 text-center text-xs text-white/40 border border-dashed border-white/10 rounded-lg">
              No jobs recorded yet.
            </div>
          ) : (
            <div className="flex flex-col gap-2 max-h-[460px] overflow-y-auto">
              {jobs.map((j) => {
                const isSelected = activeJob?.id === j.id;
                return (
                  <button
                    key={j.id}
                    type="button"
                    onClick={() => onSelectJob && onSelectJob(j.id)}
                    className={`p-3 rounded-lg border text-left transition-all cursor-pointer ${
                      isSelected
                        ? 'bg-blue-500/15 border-blue-500/40'
                        : 'bg-black/30 border-white/10 hover:bg-white/[0.04]'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2 mb-1">
                      <span className="font-mono text-xs font-semibold text-white">
                        {j.domain} · {j.action}
                      </span>
                      <StatusPill status={j.status} />
                    </div>
                    <div className="text-[11px] font-mono text-white/55 truncate">
                      Targets: {j.target}
                    </div>
                  </button>
                );
              })}
            </div>
          )}
        </div>
      </div>

      <div className="card">
        <div className="card-body flex flex-col gap-3">
          <div className="flex items-center justify-between gap-2">
            <CardHeader title={activeJob ? `Parsed Result (${activeJob.action})` : 'Parsed Result'} />
            {activeJob && <StatusPill status={activeJob.status} />}
          </div>
          {!activeJob ? (
            <div className="py-8 text-center text-xs text-white/40">Select a job on the left.</div>
          ) : (
            <>
              <div className="overflow-x-auto rounded-lg border border-white/10 bg-black/30">
                <table className="w-full text-left border-collapse text-xs">
                  <thead>
                    <tr className="bg-white/5 text-white/50 border-b border-white/10">
                      <th className="py-2 px-3">Device</th>
                      <th className="py-2 px-3">Status</th>
                      <th className="py-2 px-3">Updated</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-white/5">
                    {hostStatuses.length === 0 ? (
                      <tr>
                        <td colSpan={3} className="py-3 px-3 text-center text-white/40 font-mono">
                          Waiting for worker...
                        </td>
                      </tr>
                    ) : (
                      hostStatuses.map((hs) => (
                        <tr key={hs.hostname}>
                          <td className="py-2 px-3 font-mono font-semibold text-white">{hs.hostname}</td>
                          <td className="py-2 px-3">
                            <StatusPill status={hs.status} />
                          </td>
                          <td className="py-2 px-3 font-mono text-[10.5px] text-white/45">
                            {hs.updated_at ? new Date(hs.updated_at).toLocaleTimeString() : '—'}
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>

              <StructuredResultCards
                domain={activeJob.domain}
                action={activeJob.action}
                rawOutput={activeJob.output_log}
                fallbackHost={activeJob.target}
              />
            </>
          )}
        </div>
      </div>
    </div>
  );
}

function TaskModal({ task, selectedHosts, onClose, onExecute }) {
  const [username, setUsername] = useState('');
  const [extraParam, setExtraParam] = useState('');

  if (!task) return null;

  const needsPassword = task.action === 'set-password';
  const needsGroup = task.action === 'add-group' || task.action === 'remove-group';
  const needsCommand = task.action === 'grant-command';
  const needsExtraInput = needsPassword || needsGroup || needsCommand;

  let extraInputLabel = '';
  let extraPlaceholder = '';
  if (needsPassword) {
    extraInputLabel = 'New Password (--password)';
    extraPlaceholder = '••••••••';
  } else if (needsGroup) {
    extraInputLabel = 'Group Name (--group)';
    extraPlaceholder = 'e.g. sudo or wheel';
  } else if (needsCommand) {
    extraInputLabel = 'Allowed Command (--command)';
    extraPlaceholder = 'e.g. /usr/bin/systemctl restart nginx';
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 backdrop-blur-sm p-4">
      <motion.div
        initial={{ opacity: 0, scale: 0.95 }}
        animate={{ opacity: 1, scale: 1 }}
        exit={{ opacity: 0, scale: 0.95 }}
        className="w-full max-w-md rounded-xl p-5 border border-white/10 shadow-2xl"
        style={{ background: '#16171b' }}
      >
        <h3 className="text-sm font-semibold text-white mb-1">Playbook: {task.title}</h3>
        <p className="text-xs text-white/40 mb-4">
          Devices: <code className="text-blue-400">{selectedHosts.join(', ') || 'None'}</code>
        </p>

        <div className="flex flex-col gap-3 mb-5">
          {task.requiresUser !== false && (
            <Input
              label="Target Username (--username)"
              placeholder="e.g. john.doe"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
            />
          )}

          {needsExtraInput && (
            <Input
              label={extraInputLabel}
              type={needsPassword ? 'password' : 'text'}
              placeholder={extraPlaceholder}
              value={extraParam}
              onChange={(e) => setExtraParam(e.target.value)}
            />
          )}
        </div>

        <div className="flex justify-end gap-2">
          <button
            onClick={onClose}
            className="px-3 py-1.5 rounded-md text-xs text-white/60 hover:text-white hover:bg-white/5 transition-colors"
          >
            Cancel
          </button>
          <button
            disabled={selectedHosts.length === 0 || (task.requiresUser !== false && !username.trim())}
            onClick={() => onExecute(task.action, { username: username.trim(), extraParam: extraParam.trim() })}
            className="px-4 py-1.5 rounded-md text-xs font-medium bg-blue-600 hover:bg-blue-500 text-white disabled:opacity-40 transition-colors"
          >
            Run
          </button>
        </div>
      </motion.div>
    </div>
  );
}

function ActionCard({ title, sub, domain, action, selectedHosts, allDevices, getParams, color = '#4d9bff', icon: Icon, children, onJobQueued, disabled }) {
  const [submitting, setSubmitting] = useState(false);
  const [notice, setNotice] = useState(null);

  async function run() {
    setSubmitting(true);
    setNotice(null);
    try {
      const extra = getParams ? getParams() : {};
      const job = await submitJobToSupabase({
        domain,
        action,
        selectedHosts,
        params: extra,
        allDevices,
      });
      setNotice({
        ok: true,
        text: `Queued (${String(job.id || '').slice(0, 8)}): online hosts run now, offline hosts are queued.`,
      });
      if (onJobQueued && job.id) onJobQueued(job.id);
    } catch (e) {
      setNotice({ ok: false, text: e.message });
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <motion.div
      className="card flex flex-col gap-[10px]"
      style={{ borderTop: `2px solid ${color}` }}
      whileHover={{ y: -2 }}
      transition={{ type: 'spring', stiffness: 360, damping: 28 }}
    >
      <MeshTexture color={color} cx="90%" cy="20%" opacity={0.07} />
      <div className="card-body flex flex-col gap-[10px]">
        <div className="flex items-start gap-[9px]">
          {Icon && (
            <div
              className="flex items-center justify-center rounded-[7px] flex-shrink-0 mt-0.5"
              style={{ width: 28, height: 28, background: `${color}14` }}
            >
              <Icon color={color} size={14} />
            </div>
          )}
          <div>
            <div style={{ fontSize: 13, fontWeight: 600, color: '#efefed' }}>{title}</div>
            {sub && <div style={{ fontSize: 10.5, color: 'rgba(255,255,255,0.35)' }}>{sub}</div>}
          </div>
        </div>

        {children}

        <motion.button
          className="btn-accent flex items-center justify-center gap-2"
          style={{ background: color, color: color === '#17c97c' ? '#051a0e' : 'white', fontSize: 11.5, padding: '7px 12px' }}
          onClick={run}
          disabled={submitting || disabled || selectedHosts.length === 0}
          whileTap={!submitting && !disabled ? { scale: 0.97 } : {}}
        >
          {submitting ? (
            <>
              <Spinner size={12} color="currentColor" /> Queueing…
            </>
          ) : (
            <>▶ Run on {selectedHosts.length} Device(s)</>
          )}
        </motion.button>

        {notice && (
          <div
            className={`p-2 rounded-lg border text-[11px] font-mono ${
              notice.ok
                ? 'bg-emerald-950/40 border-emerald-500/30 text-emerald-300'
                : 'bg-red-950/40 border-red-500/30 text-red-300'
            }`}
          >
            {notice.text}
          </div>
        )}
      </div>
    </motion.div>
  );
}

const ic = (color, size = 14) => ({ width: size, height: size, stroke: color || 'currentColor', strokeWidth: 2, fill: 'none' });
function UsersI({ color, size }) { return <svg {...ic(color, size)} viewBox="0 0 24 24"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2" /><circle cx="9" cy="7" r="4" /><path d="M23 21v-2a4 4 0 0 1 0 7.75" /></svg>; }
function CfgI({ color, size }) { return <svg {...ic(color, size)} viewBox="0 0 24 24"><circle cx="12" cy="12" r="3" /><path d="M12 1v2M12 21v2M4.22 4.22l1.42 1.42M18.36 18.36l1.42 1.42M1 12h2M21 12h2M4.22 19.78l1.42-1.42M18.36 5.64l1.42-1.42" /></svg>; }
function DefaultI({ color, size }) { return <svg {...ic(color, size)} viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2" /><path d="M9 3v18" /></svg>; }

export function UsersPage() {
  const saved = readSession('syntrix_users_page_v10', {});
  const selector = useTargetDeviceSelector('syntrix_users_targets_v10');

  const [tab, setTab] = useState(saved.tab || 'actions');
  const [selectedJobId, setSelectedJobId] = useState(saved.selectedJobId || null);
  const [createUser, setCreateUser] = useState(saved.createUser || '');
  const [deleteUser, setDeleteUser] = useState(saved.deleteUser || '');
  const [activeTaskModal, setActiveTaskModal] = useState(null);

  useEffect(() => {
    writeSession('syntrix_users_page_v10', { tab, selectedJobId, createUser, deleteUser });
  }, [tab, selectedJobId, createUser, deleteUser]);

  const allPlaybooks = [
    { title: 'Create User', action: 'create', requiresUser: true },
    { title: 'Delete User', action: 'delete', requiresUser: true },
    { title: 'List All Users', action: 'list', requiresUser: false },
    { title: 'Lock User Account', action: 'lock', requiresUser: true },
    { title: 'Unlock User Account', action: 'unlock', requiresUser: true },
    { title: 'Grant Admin Privilege', action: 'grant-admin', requiresUser: true },
    { title: 'Revoke Admin Privilege', action: 'revoke-admin', requiresUser: true },
    { title: 'Grant Command Privilege', action: 'grant-command', requiresUser: true },
    { title: 'Set User Password', action: 'set-password', requiresUser: true },
    { title: 'Add to System Group', action: 'add-group', requiresUser: true },
    { title: 'Remove from System Group', action: 'remove-group', requiresUser: true },
  ];

  async function executeModalTask(action, rawParams) {
    setActiveTaskModal(null);
    const params = {};
    if (rawParams.username) params.username = rawParams.username;
    if (action === 'set-password' && rawParams.extraParam) params.password = rawParams.extraParam;
    else if ((action === 'add-group' || action === 'remove-group') && rawParams.extraParam) params.group = rawParams.extraParam;
    else if (action === 'grant-command' && rawParams.extraParam) params.command = rawParams.extraParam;

    const job = await submitJobToSupabase({
      domain: 'user',
      action,
      selectedHosts: selector.selectedHosts,
      params,
      allDevices: selector.devices,
    });
    if (job?.id) setSelectedJobId(job.id);
    setTab('monitor');
  }

  return (
    <PageShell
      title="Users & Access Management"
      domain="user"
      icon={UsersI}
      color="#4d9bff"
      description="Manage user accounts on selected online devices and queue offline hosts."
    >
      <div className="flex gap-2" role="tablist">
        {[
          ['actions', 'User actions'],
          ['monitor', 'Jobs & parsed results'],
        ].map(([id, label]) => (
          <button
            key={id}
            role="tab"
            aria-selected={tab === id}
            onClick={() => setTab(id)}
            className={tab === id ? 'btn-accent' : 'btn-ghost'}
          >
            {label}
          </button>
        ))}
      </div>

      {tab === 'actions' ? (
        <>
          <CompactGroupedDeviceBar {...selector} />

          <div className="grid gap-[12px]" style={{ gridTemplateColumns: '1fr 1fr' }}>
            <ActionCard
              title="Create Account"
              sub="Add a system user account"
              domain="user"
              action="create"
              selectedHosts={selector.selectedHosts}
              allDevices={selector.devices}
              getParams={() => ({ username: createUser.trim() })}
              disabled={!createUser.trim()}
              color="#17c97c"
              icon={UsersI}
              onJobQueued={(jobId) => {
                setSelectedJobId(jobId);
                setTab('monitor');
              }}
            >
              <Input
                label="Username (--username)"
                placeholder="e.g. john.doe"
                value={createUser}
                onChange={(e) => setCreateUser(e.target.value)}
              />
            </ActionCard>

            <ActionCard
              title="List Users"
              sub="Fetch user accounts across selected devices"
              domain="user"
              action="list"
              selectedHosts={selector.selectedHosts}
              allDevices={selector.devices}
              color="#4d9bff"
              icon={UsersI}
              onJobQueued={(jobId) => {
                setSelectedJobId(jobId);
                setTab('monitor');
              }}
            />

            <ActionCard
              title="Delete Account"
              sub="Remove a user account"
              domain="user"
              action="delete"
              selectedHosts={selector.selectedHosts}
              allDevices={selector.devices}
              getParams={() => ({ username: deleteUser.trim() })}
              disabled={!deleteUser.trim()}
              color="#e05555"
              icon={UsersI}
              onJobQueued={(jobId) => {
                setSelectedJobId(jobId);
                setTab('monitor');
              }}
            >
              <Input
                label="Username to delete (--username)"
                placeholder="e.g. john.doe"
                value={deleteUser}
                onChange={(e) => setDeleteUser(e.target.value)}
              />
            </ActionCard>

            <motion.div className="card" whileHover={{ y: -2 }}>
              <div className="card-body flex flex-col gap-2">
                <CardHeader title="User Playbooks" />
                <div className="flex flex-col divide-y divide-white/5 max-h-[220px] overflow-y-auto pr-1">
                  {allPlaybooks.map((t) => (
                    <div key={t.action} className="flex items-center justify-between py-1.5">
                      <span style={{ fontSize: 11.5, color: '#efefed' }}>{t.title}</span>
                      <button
                        disabled={selector.selectedHosts.length === 0}
                        onClick={() => setActiveTaskModal(t)}
                        className="px-2.5 py-1 rounded text-[11px] font-medium bg-white/5 hover:bg-white/10 text-blue-400 hover:text-blue-300 disabled:opacity-40 transition-colors"
                      >
                        Run
                      </button>
                    </div>
                  ))}
                </div>
              </div>
            </motion.div>
          </div>
        </>
      ) : (
        <DomainJobMonitor domain="user" selectedJobId={selectedJobId} onSelectJob={setSelectedJobId} />
      )}

      <AnimatePresence>
        {activeTaskModal && (
          <TaskModal
            task={activeTaskModal}
            selectedHosts={selector.selectedHosts}
            onClose={() => setActiveTaskModal(null)}
            onExecute={executeModalTask}
          />
        )}
      </AnimatePresence>
    </PageShell>
  );
}

function GenericDomainPage({ title, domain, color = '#4d9bff', description, actionName }) {
  const key = `syntrix_generic_domain_v10_${domain.toLowerCase()}`;
  const saved = readSession(key, {});
  const selector = useTargetDeviceSelector(`${key}_targets`);

  const [tab, setTab] = useState(saved.tab || 'new');
  const [selectedJobId, setSelectedJobId] = useState(saved.selectedJobId || null);

  useEffect(() => {
    writeSession(key, { tab, selectedJobId });
  }, [key, tab, selectedJobId]);

  const act = actionName ? actionName.toLowerCase() : 'run';

  return (
    <PageShell title={title} domain={domain} icon={DefaultI} color={color} description={description}>
      <div className="flex gap-2" role="tablist">
        {[
          ['new', `New ${domain} task`],
          ['monitor', 'Jobs & parsed results'],
        ].map(([id, label]) => (
          <button
            key={id}
            role="tab"
            aria-selected={tab === id}
            onClick={() => setTab(id)}
            className={tab === id ? 'btn-accent' : 'btn-ghost'}
          >
            {label}
          </button>
        ))}
      </div>

      {tab === 'new' ? (
        <>
          <CompactGroupedDeviceBar {...selector} />
          <ActionCard
            title={`Run ${actionName || title}`}
            sub={`Runs ${domain.toLowerCase()} ${act} on selected online devices; queues offline devices`}
            domain={domain.toLowerCase()}
            action={act}
            selectedHosts={selector.selectedHosts}
            allDevices={selector.devices}
            color={color}
            icon={DefaultI}
            onJobQueued={(jobId) => {
              setSelectedJobId(jobId);
              setTab('monitor');
            }}
          />
        </>
      ) : (
        <DomainJobMonitor domain={domain.toLowerCase()} selectedJobId={selectedJobId} onSelectJob={setSelectedJobId} />
      )}
    </PageShell>
  );
}

export function SoftwarePage() { return <GenericDomainPage title="Software Management" domain="software" color="#3b82f6" description="Package installations and updates" />; }
export function ConfigPage() { return <GenericDomainPage title="Configuration Files" domain="config" color="#f59e0b" description="System configurations and templates" />; }

export function MonitorPage() {
  const saved = readSession('syntrix_monitor_page_v10', {});
  const selector = useTargetDeviceSelector('syntrix_monitor_targets_v10');

  const [tab, setTab] = useState(saved.tab || 'new');
  const [selectedJobId, setSelectedJobId] = useState(saved.selectedJobId || null);
  const [processName, setProcessName] = useState(saved.processName || '');

  useEffect(() => {
    writeSession('syntrix_monitor_page_v10', { tab, selectedJobId, processName });
  }, [tab, selectedJobId, processName]);

  return (
    <PageShell
      title="Infrastructure Monitoring"
      domain="monitor"
      icon={DefaultI}
      color="#17c97c"
      description="Run health, vitals, and process checks on selected online devices."
    >
      <div className="flex gap-2" role="tablist">
        {[
          ['new', 'Monitor actions'],
          ['monitor', 'Jobs & parsed results'],
        ].map(([id, label]) => (
          <button
            key={id}
            role="tab"
            aria-selected={tab === id}
            onClick={() => setTab(id)}
            className={tab === id ? 'btn-accent' : 'btn-ghost'}
          >
            {label}
          </button>
        ))}
      </div>

      {tab === 'new' ? (
        <>
          <CompactGroupedDeviceBar {...selector} />

          <div className="grid gap-[12px]" style={{ gridTemplateColumns: '1fr 1fr' }}>
            <ActionCard
              title="Health & Uptime"
              sub="monitor health"
              domain="monitor"
              action="health"
              selectedHosts={selector.selectedHosts}
              allDevices={selector.devices}
              color="#17c97c"
              icon={DefaultI}
              onJobQueued={(jobId) => {
                setSelectedJobId(jobId);
                setTab('monitor');
              }}
            />

            <ActionCard
              title="Memory & Disk Vitals"
              sub="monitor vitals"
              domain="monitor"
              action="vitals"
              selectedHosts={selector.selectedHosts}
              allDevices={selector.devices}
              color="#4d9bff"
              icon={DefaultI}
              onJobQueued={(jobId) => {
                setSelectedJobId(jobId);
                setTab('monitor');
              }}
            />

            <ActionCard
              title="Running Processes"
              sub="monitor processes"
              domain="monitor"
              action="processes"
              selectedHosts={selector.selectedHosts}
              allDevices={selector.devices}
              color="#a855f7"
              icon={DefaultI}
              onJobQueued={(jobId) => {
                setSelectedJobId(jobId);
                setTab('monitor');
              }}
            />

            <ActionCard
              title="Kill Process"
              sub="monitor kill-process"
              domain="monitor"
              action="kill-process"
              selectedHosts={selector.selectedHosts}
              allDevices={selector.devices}
              getParams={() => ({ process_name: processName.trim() })}
              disabled={!processName.trim()}
              color="#e05555"
              icon={DefaultI}
              onJobQueued={(jobId) => {
                setSelectedJobId(jobId);
                setTab('monitor');
              }}
            >
              <Input
                label="Process Name (--process-name)"
                placeholder="e.g. nginx, python3"
                value={processName}
                onChange={(e) => setProcessName(e.target.value)}
              />
            </ActionCard>
          </div>
        </>
      ) : (
        <DomainJobMonitor domain="monitor" selectedJobId={selectedJobId} onSelectJob={setSelectedJobId} />
      )}
    </PageShell>
  );
}

export function PatchesPage() { return <GenericDomainPage title="Patch Management" domain="patches" color="#ec4899" description="System patch levels and upgrades" />; }
export function ServicesPage() { return <GenericDomainPage title="System Services" domain="services" color="#8b5cf6" description="Daemon status and lifecycle control" />; }
export function NetworkPage() { return <GenericDomainPage title="Network Management" domain="network" color="#06b6d4" description="Interface and routing settings" />; }
export function LogsPage() { return <GenericDomainPage title="Log Collection" domain="logs" color="#64748b" description="Syslog and journald inspection" />; }
export function ProvisionPage() { return <GenericDomainPage title="Host Provisioning" domain="provision" color="#f43f5e" description="Automated initial setup" />; }
export function CompliancePage() { return <GenericDomainPage title="Security Compliance" domain="compliance" color="#14b8a6" description="Audit benchmarks and CIS checks" />; }
export function DiagnosticsPage() { return <GenericDomainPage title="System Diagnostics" domain="diagnostics" color="#eab308" description="Hardware and network testing" />; }
export function AlertsPage() { return <GenericDomainPage title="Alert Notifications" domain="alerts" color="#ef4444" description="Threshold triggers and webhooks" />; }
export function ReportsPage() { return <GenericDomainPage title="Summary Reports" domain="reports" color="#6366f1" description="Infrastructure summary exports" />; }

export function SettingsPage() {
  const saved = readSession('syntrix_settings_v10', { autoLaunch: true });
  const [autoLaunch, setAutoLaunch] = useState(saved.autoLaunch);

  function toggleAutoLaunch(v) {
    setAutoLaunch(v);
    writeSession('syntrix_settings_v10', { autoLaunch: v });
  }

  return (
    <PageShell title="Settings" domain="System" icon={CfgI} color="rgba(255,255,255,0.38)" description="App preferences">
      <div className="card max-w-[500px]">
        <div className="card-body">
          <CardHeader title="General Preferences" />
          <div className="flex items-center justify-between py-[11px]">
            <div>
              <div style={{ fontSize: 12, color: 'rgba(255,255,255,0.72)' }}>Launch on startup</div>
              <div style={{ fontSize: 10, color: 'rgba(255,255,255,0.28)' }}>Opens automatically on system boot</div>
            </div>
            <Toggle on={autoLaunch} onChange={toggleAutoLaunch} />
          </div>
        </div>
      </div>
    </PageShell>
  );
}