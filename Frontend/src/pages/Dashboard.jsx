// src/pages/Dashboard.jsx
import React, { useEffect, useState, useCallback, useRef } from 'react';
import { motion } from 'framer-motion';
import { useNavigate } from 'react-router-dom';
import { CardHeader, StatusDot, CountUp, ProgressBar, MeshTexture } from '../components/ui';
import GaugeRing from '../components/ui/GaugeRing';
import { supabase } from '../api/client';

const DASHBOARD_STATE_KEY = 'syntrix_dashboard_state_v8';
const LAST_TELEMETRY_ENQUEUE_KEY = 'syntrix_last_telemetry_enqueue_ms_v2';
const TELEMETRY_INTERVAL_MS = 600000; // 10 minutes

function readDashboardState() {
  try {
    const raw = sessionStorage.getItem(DASHBOARD_STATE_KEY);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

function writeDashboardState(next) {
  try {
    sessionStorage.setItem(DASHBOARD_STATE_KEY, JSON.stringify(next));
  } catch {
    // Ignore storage errors
  }
}

function readLastTelemetryEnqueueMs() {
  try {
    const raw = localStorage.getItem(LAST_TELEMETRY_ENQUEUE_KEY);
    const parsed = Number(raw);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
  } catch {
    return 0;
  }
}

function writeLastTelemetryEnqueueMs(ms) {
  try {
    localStorage.setItem(LAST_TELEMETRY_ENQUEUE_KEY, String(ms));
  } catch {
    // Ignore storage errors
  }
}

function isLocalDevice(device) {
  const h = String(device?.hostname || '').trim().toLowerCase();
  const ip = String(device?.ip_address || '').trim().toLowerCase();
  return h === 'wsl_local' || h === 'win_local' || ip === 'localhost' || ip === '127.0.0.1';
}

let telemetryCache = {
  nodes: [],
  jobs: [],
  activity: [],
  tasks: [],
  lastSynced: null,
};

const ctr = {
  hidden: {},
  show: { transition: { staggerChildren: 0.05 } },
};

const itm = {
  hidden: { opacity: 0, y: 7 },
  show: { opacity: 1, y: 0, transition: { duration: 0.25, ease: 'easeOut' } },
};

function numberOrNull(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return null;
  return Number(val);
}

function StatusBadge({ status }) {
  const norm = String(status || 'unknown').trim().toLowerCase();

  let fg = '#93c5fd';
  let bg = 'rgba(59, 130, 246, 0.2)';
  let border = 'rgba(96, 165, 250, 0.55)';
  let text = norm.toUpperCase();

  if (norm === 'online' || norm === 'completed' || norm === 'success') {
    fg = '#34d399';
    bg = 'rgba(16, 185, 129, 0.2)';
    border = 'rgba(52, 211, 153, 0.6)';
  } else if (norm === 'off' || norm === 'offline' || norm === 'failed' || norm === 'error') {
    fg = '#f87171';
    bg = 'rgba(239, 68, 68, 0.22)';
    border = 'rgba(248, 113, 113, 0.6)';
    if (norm === 'off') text = 'OFFLINE';
  } else if (norm === 'partial' || norm === 'queued_offline' || norm === 'warn') {
    fg = '#fbbf24';
    bg = 'rgba(245, 158, 11, 0.22)';
    border = 'rgba(251, 191, 36, 0.6)';
  } else if (norm === 'running' || norm === 'pending') {
    fg = '#60a5fa';
    bg = 'rgba(59, 130, 246, 0.22)';
    border = 'rgba(96, 165, 250, 0.6)';
  }

  return (
    <span
      style={{
        display: 'inline-flex',
        alignItems: 'center',
        justifyContent: 'center',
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
      {text}
    </span>
  );
}

export default function Dashboard() {
  const navigate = useNavigate();
  const savedUi = readDashboardState();

  const isFetchingRef = useRef(false);
  const isEnqueueingRef = useRef(false);
  const refreshVersion = useRef(0);

  const [nodes, setNodes] = useState(telemetryCache.nodes);
  const [jobs, setJobs] = useState(telemetryCache.jobs);
  const [activity, setActivity] = useState(telemetryCache.activity);
  const [tasks, setTasks] = useState(telemetryCache.tasks);
  const [lastSynced, setLastSynced] = useState(telemetryCache.lastSynced);
  const [loading, setLoading] = useState(telemetryCache.nodes.length === 0);
  const [actionNotice, setActionNotice] = useState(savedUi?.actionNotice || null);

  const [statusFilter, setStatusFilter] = useState(savedUi?.statusFilter || 'all');
  const [page, setPage] = useState(savedUi?.page || 1);
  const pageSize = 8;

  useEffect(() => {
    writeDashboardState({
      statusFilter,
      page,
      actionNotice,
    });
  }, [statusFilter, page, actionNotice]);

  const loadDashboardState = useCallback(async () => {
    if (isFetchingRef.current) return;
    isFetchingRef.current = true;
    const requestVersion = refreshVersion.current;
    setLoading(true);

    try {
      const [devicesResult, jobsResult] = await Promise.all([
        supabase
          .from('devices')
          .select('id, hostname, ip_address, os_type, is_online, cpu_percent, ram_percent, disk_percent, last_seen')
          .order('hostname'),
        supabase
          .from('jobs')
          .select('id, domain, action, target, target_lab, status, created_at, started_at, finished_at')
          .order('created_at', { ascending: false })
          .limit(20),
      ]);

      if (devicesResult.error) throw new Error(devicesResult.error.message);
      if (jobsResult.error) throw new Error(jobsResult.error.message);
      if (requestVersion !== refreshVersion.current) return;

      const devices = devicesResult.data || [];
      const jobRows = (jobsResult.data || []).map((job) =>
        String(job.domain || '').trim().toLowerCase() === 'telemetry' && job.status === 'partial'
          ? { ...job, status: 'completed' }
          : job
      );

      const mappedNodes = devices.map((device) => {
        const online = isLocalDevice(device) ? true : Boolean(device.is_online);
        return {
          id: device.id,
          name: device.hostname,
          ip: device.ip_address,
          os: device.os_type === 'windows' ? 'Windows' : 'Linux',
          status: online ? 'online' : 'off',
          cpu: numberOrNull(device.cpu_percent),
          ram: numberOrNull(device.ram_percent),
          disk: numberOrNull(device.disk_percent),
          lastSeen: device.last_seen,
        };
      });

      const mappedActivity = jobRows.map((job) => ({
        type: job.status === 'completed' ? 'ok' : 'err',
        status: job.status,
        title: `${job.domain} ${job.action}`,
        host: job.target,
        time: job.finished_at || job.started_at || job.created_at,
      }));

      const mappedTasks = jobRows
        .filter((job) => ['pending', 'running', 'partial'].includes(job.status))
        .map((job) => ({
          name: `${job.domain} ${job.action}`,
          host: job.target,
          status: job.status,
        }));

      const latestTelemetry = devices
        .map((device) => device.last_seen)
        .filter(Boolean)
        .sort()
        .at(-1);

      const syncedLabel = latestTelemetry
        ? new Date(latestTelemetry).toLocaleTimeString()
        : new Date().toLocaleTimeString();

      telemetryCache = {
        nodes: mappedNodes,
        jobs: jobRows,
        activity: mappedActivity,
        tasks: mappedTasks,
        lastSynced: syncedLabel,
      };

      setNodes(mappedNodes);
      setJobs(jobRows);
      setActivity(mappedActivity);
      setTasks(mappedTasks);
      setLastSynced(syncedLabel);
    } catch (err) {
      if (requestVersion === refreshVersion.current) {
        console.error('Error loading dashboard state:', err);
        setActionNotice({ ok: false, text: `Database read error: ${err.message}`, at: new Date().toLocaleTimeString() });
      }
    } finally {
      isFetchingRef.current = false;
      if (requestVersion === refreshVersion.current) {
        setLoading(false);
      }
    }
  }, []);

  const enqueueTelemetryJob = useCallback(async ({ forceManual = false } = {}) => {
    if (isEnqueueingRef.current) return;
    isEnqueueingRef.current = true;
    const requestVersion = refreshVersion.current;

    try {
      const { data: activeJobs, error: activeErr } = await supabase
        .from('jobs')
        .select('id, status')
        .eq('domain', 'telemetry')
        .eq('action', 'get-stats')
        .in('status', ['pending', 'running'])
        .limit(1);

      if (activeErr) {
        throw new Error(activeErr.message);
      }

      if (activeJobs && activeJobs.length > 0) {
        if (requestVersion !== refreshVersion.current) return;
        if (forceManual) {
          setActionNotice({
            ok: true,
            text: `Telemetry job (${String(activeJobs[0].id).slice(0, 8)}...) is already ${activeJobs[0].status}.`,
            at: new Date().toLocaleTimeString(),
          });
        }
        return;
      }

      const nowMs = Date.now();
      const lastEnqueueMs = readLastTelemetryEnqueueMs();
      const elapsedMs = nowMs - lastEnqueueMs;

      if (!forceManual && lastEnqueueMs > 0 && elapsedMs < TELEMETRY_INTERVAL_MS) {
        return;
      }

      const { data, error } = await supabase
        .from('jobs')
        .insert({
          domain: 'telemetry',
          action: 'get-stats',
          target: 'all',
          target_lab: 'all',
          params: { target: 'all' },
          status: 'pending',
        })
        .select('id, status')
        .single();

      if (error) {
        console.error('Supabase insert error on jobs:', error);
        throw new Error(error.message);
      }
      if (requestVersion !== refreshVersion.current) return;

      writeLastTelemetryEnqueueMs(nowMs);
      setActionNotice({
        ok: true,
        text: `${forceManual ? 'Manual Sync' : 'Scheduled 10m'} telemetry job (${String(data?.id || '').slice(0, 8)}...) queued for "all".`,
        at: new Date().toLocaleTimeString(),
      });
    } catch (err) {
      if (requestVersion === refreshVersion.current) {
        console.error('Error creating telemetry job:', err);
        setActionNotice({
          ok: false,
          text: `Telemetry insert failed: ${err.message}`,
          at: new Date().toLocaleTimeString(),
        });
      }
    } finally {
      isEnqueueingRef.current = false;
      if (requestVersion === refreshVersion.current) {
        await loadDashboardState();
      }
    }
  }, [loadDashboardState]);

  useEffect(() => {
    loadDashboardState();
    enqueueTelemetryJob({ forceManual: false });
    const refreshInterval = setInterval(loadDashboardState, 15000);
    const telemetryInterval = setInterval(() => {
      enqueueTelemetryJob({ forceManual: false });
    }, TELEMETRY_INTERVAL_MS);
    return () => {
      clearInterval(refreshInterval);
      clearInterval(telemetryInterval);
      refreshVersion.current += 1;
    };
  }, [loadDashboardState, enqueueTelemetryJob]);

  const totalNodes = nodes.length;
  const onlineNodes = nodes.filter((n) => n.status === 'online').length;
  const offNodes = nodes.filter((n) => n.status === 'off').length;

  const cpuSamples = nodes.map((n) => n.cpu).filter((v) => v !== null);
  const ramSamples = nodes.map((n) => n.ram).filter((v) => v !== null);

  const avgCpu = cpuSamples.length > 0
    ? Math.round(cpuSamples.reduce((acc, curr) => acc + curr, 0) / cpuSamples.length)
    : 0;

  const avgRam = ramSamples.length > 0
    ? Math.round(ramSamples.reduce((acc, curr) => acc + curr, 0) / ramSamples.length)
    : 0;

  const healthPercentage = totalNodes > 0 ? Math.round((onlineNodes / totalNodes) * 100) : 0;

  const sortedNodes = [...nodes].sort((a, b) => {
    if (a.status !== b.status) return a.status === 'online' ? -1 : 1;
    return a.name.localeCompare(b.name, undefined, { numeric: true });
  });

  const filteredNodes = sortedNodes.filter((n) => (statusFilter === 'all' ? true : n.status === statusFilter));
  const totalPages = Math.max(1, Math.ceil(filteredNodes.length / pageSize));
  const currentPage = Math.min(page, totalPages);
  const startIdx = (currentPage - 1) * pageSize;
  const pagedNodes = filteredNodes.slice(startIdx, startIdx + pageSize);

  const winEnd = Math.min(totalPages, Math.max(1, currentPage - 2) + 4);
  const winStart = Math.max(1, winEnd - 4);
  const pageNumbers = Array.from({ length: winEnd - winStart + 1 }, (_, i) => winStart + i);

  const pageBtn = (active, disabled) => ({
    minWidth: 26,
    height: 26,
    padding: '0 8px',
    borderRadius: 6,
    border: '1px solid ' + (active ? 'rgba(77,155,255,0.5)' : 'rgba(255,255,255,0.08)'),
    background: active ? 'rgba(77,155,255,0.18)' : 'rgba(255,255,255,0.03)',
    color: active ? '#4d9bff' : 'rgba(255,255,255,0.6)',
    fontSize: 10.5,
    fontWeight: 600,
    cursor: disabled ? 'not-allowed' : 'pointer',
    opacity: disabled ? 0.4 : 1,
  });

  return (
    <div className="page-enter flex-1 overflow-y-auto" style={{ padding: '18px 20px', display: 'flex', flexDirection: 'column', gap: 14 }}>
      <div className="flex items-center justify-between px-1 flex-wrap gap-3">
        <div>
          <h1 style={{ fontSize: 18, fontWeight: 700, color: '#efefed', letterSpacing: '-0.02em', margin: 0 }}>
            Syntrix Operations Dashboard
          </h1>
          <p style={{ fontSize: 11, color: 'rgba(255,255,255,0.4)', margin: '2px 0 0 0' }}>
            Supabase fleet telemetry (every 10 min or manual Sync Now) & job queue status
          </p>
        </div>

        <div className="flex items-center gap-3 flex-wrap">
          <div style={{ fontSize: 10.5, color: 'rgba(255,255,255,0.35)', textAlign: 'right' }}>
            Last Telemetry: <span style={{ color: '#efefed', fontWeight: 600 }}>{lastSynced || 'Loading...'}</span>
          </div>

          <button
            onClick={() => navigate('/deployments')}
            className="btn-ghost flex items-center gap-1.5 px-3 py-1.5 rounded-[7px]"
            style={{ fontSize: 11, fontWeight: 600 }}
          >
            🚀 Deployments
          </button>

          <button
            onClick={() => enqueueTelemetryJob({ forceManual: true })}
            disabled={loading}
            className="flex items-center gap-2 px-3 py-1.5 rounded-[7px] border cursor-pointer transition-all"
            style={{
              background: loading ? 'rgba(255,255,255,0.03)' : 'rgba(77,155,255,0.12)',
              borderColor: 'rgba(77,155,255,0.3)',
              color: '#4d9bff',
              fontSize: 11,
              fontWeight: 600,
            }}
            title="Queue a telemetry job now if none is currently pending/running and refresh"
          >
            <span style={{ display: 'inline-block', transform: loading ? 'rotate(360deg)' : 'none', transition: 'transform 0.8s linear' }}>
              🔄
            </span>
            {loading ? 'Syncing...' : 'Sync Now'}
          </button>
        </div>
      </div>

      {actionNotice && (
        <div className="card">
          <div className="card-body py-2.5 px-4 flex items-center justify-between text-xs font-mono">
            <span style={{ color: actionNotice.ok ? '#34d399' : '#f87171' }}>
              {actionNotice.at ? `[${actionNotice.at}] ` : ''}{actionNotice.text}
            </span>
            <button onClick={() => setActionNotice(null)} className="text-white/40 hover:text-white">✕</button>
          </div>
        </div>
      )}

      <motion.div className="grid gap-[12px]" style={{ gridTemplateColumns: 'repeat(4, 1fr)' }} variants={ctr} initial="hidden" animate="show">
        {[
          { label: 'Total Managed Devices', value: totalNodes, sub: `${offNodes} Offline`, color: '#4d9bff', icon: '🖥' },
          { label: 'Online & Active', value: onlineNodes, sub: `${healthPercentage}% Health`, color: '#17c97c', icon: '📡' },
          { label: 'Avg CPU Load', value: `${avgCpu}%`, sub: 'Fleet Hardware', color: '#f0a020', icon: '⚡' },
          { label: 'Avg Memory Allocated', value: `${avgRam}%`, sub: 'Fleet RAM', color: '#a855f7', icon: '🧠' },
        ].map((k) => (
          <motion.div key={k.label} variants={itm}>
            <div className="card">
              <MeshTexture color={k.color} cx="85%" cy="30%" opacity={0.08} />
              <div className="card-body" style={{ padding: '14px 16px' }}>
                <div className="flex items-center justify-between mb-2">
                  <div className="flex items-center justify-center rounded-[7px]" style={{ width: 26, height: 26, background: `${k.color}18`, fontSize: 12 }}>
                    {k.icon}
                  </div>
                  <div style={{ fontSize: 10, fontWeight: 500, color: 'rgba(255,255,255,0.4)' }}>{k.sub}</div>
                </div>
                <div style={{ fontSize: 10.5, fontWeight: 500, color: 'rgba(255,255,255,0.4)', marginBottom: 2 }}>{k.label}</div>
                {typeof k.value === 'number' ? (
                  <CountUp value={k.value} style={{ fontSize: 24, fontWeight: 700, letterSpacing: '-0.06em', lineHeight: 1, color: k.color }} />
                ) : (
                  <div style={{ fontSize: 24, fontWeight: 700, letterSpacing: '-0.06em', lineHeight: 1, color: k.color }}>{k.value}</div>
                )}
              </div>
            </div>
          </motion.div>
        ))}
      </motion.div>

      <motion.div className="grid gap-[12px]" style={{ gridTemplateColumns: '2fr 1fr' }} variants={ctr} initial="hidden" animate="show">
        <motion.div variants={itm} className="card">
          <MeshTexture color="#4d9bff" cx="90%" cy="20%" opacity={0.07} />
          <div className="card-body">
            <CardHeader
              title="Device Hardware Telemetry"
              action={() => navigate('/inventory')}
              actionLabel="Manage Inventory →"
            />

            <div className="flex items-center gap-2 mb-3">
              {[
                { key: 'all', label: `All (${totalNodes})` },
                { key: 'online', label: `Online (${onlineNodes})` },
                { key: 'off', label: `Offline (${offNodes})` },
              ].map((f) => (
                <button
                  key={f.key}
                  onClick={() => {
                    setStatusFilter(f.key);
                    setPage(1);
                  }}
                  style={pageBtn(statusFilter === f.key, false)}
                >
                  {f.label}
                </button>
              ))}
            </div>

            <div className="grid gap-[8px] px-[7px] pb-[7px] mb-[3px]" style={{ gridTemplateColumns: '1.2fr 110px 96px 1fr 1fr 1fr', borderBottom: '1px solid rgba(255,255,255,0.06)' }}>
              {['Hostname', 'IP Address', 'Status', 'CPU %', 'RAM %', 'Disk %'].map((h) => (
                <div key={h} className="th">{h}</div>
              ))}
            </div>

            {loading && nodes.length === 0 ? (
              <div style={{ padding: '24px 0', textAlign: 'center', fontSize: 12, color: 'rgba(255,255,255,0.3)' }}>
                Reading devices from Supabase...
              </div>
            ) : pagedNodes.length === 0 ? (
              <div style={{ padding: '24px 0', textAlign: 'center', fontSize: 12, color: 'rgba(255,255,255,0.3)' }}>
                No device records match the current filter.
              </div>
            ) : (
              pagedNodes.map((n) => {
                const cpuVal = n.cpu ?? 0;
                const ramVal = n.ram ?? 0;
                const diskVal = n.disk ?? 0;

                return (
                  <div
                    key={n.id || n.name}
                    className="grid items-center gap-[8px] px-[7px] py-[7px] rounded-[7px] border border-transparent hover:bg-white/[0.02]"
                    style={{ gridTemplateColumns: '1.2fr 110px 96px 1fr 1fr 1fr' }}
                  >
                    <div className="flex items-center gap-[7px]">
                      <StatusDot status={n.status} />
                      <span style={{ fontSize: 11.5, fontWeight: 600, color: '#efefed', fontFamily: 'monospace' }}>
                        {n.name}
                      </span>
                    </div>

                    <div style={{ fontSize: 10.5, color: 'rgba(255,255,255,0.55)', fontFamily: 'monospace' }}>
                      {n.ip}
                    </div>

                    <div>
                      <StatusBadge status={n.status} />
                    </div>

                    <div>
                      <div style={{ fontSize: 9.5, color: cpuVal > 80 ? '#f87171' : 'rgba(255,255,255,0.65)', marginBottom: 2 }}>
                        {n.cpu !== null ? `${n.cpu}%` : '—'}
                      </div>
                      <ProgressBar value={cpuVal} height={3} />
                    </div>

                    <div>
                      <div style={{ fontSize: 9.5, color: ramVal > 85 ? '#f87171' : 'rgba(255,255,255,0.65)', marginBottom: 2 }}>
                        {n.ram !== null ? `${n.ram}%` : '—'}
                      </div>
                      <ProgressBar value={ramVal} height={3} />
                    </div>

                    <div>
                      <div style={{ fontSize: 9.5, color: diskVal > 90 ? '#f87171' : 'rgba(255,255,255,0.65)', marginBottom: 2 }}>
                        {n.disk !== null ? `${n.disk}%` : '—'}
                      </div>
                      <ProgressBar value={diskVal} height={3} />
                    </div>
                  </div>
                );
              })
            )}

            {totalPages > 1 && (
              <div className="flex items-center justify-between mt-3 pt-2" style={{ borderTop: '1px solid rgba(255,255,255,0.045)' }}>
                <span style={{ fontSize: 10, color: 'rgba(255,255,255,0.35)' }}>
                  Showing {startIdx + 1}–{Math.min(startIdx + pageSize, filteredNodes.length)} of {filteredNodes.length}
                </span>
                <div className="flex items-center gap-1">
                  <button style={pageBtn(false, currentPage === 1)} disabled={currentPage === 1} onClick={() => setPage((p) => Math.max(1, p - 1))}>
                    ‹
                  </button>
                  {pageNumbers.map((num) => (
                    <button key={num} style={pageBtn(num === currentPage, false)} onClick={() => setPage(num)}>
                      {num}
                    </button>
                  ))}
                  <button style={pageBtn(false, currentPage === totalPages)} disabled={currentPage === totalPages} onClick={() => setPage((p) => Math.min(totalPages, p + 1))}>
                    ›
                  </button>
                </div>
              </div>
            )}
          </div>
        </motion.div>

        <motion.div variants={itm} className="card flex flex-col">
          <MeshTexture color="#17c97c" cx="85%" cy="25%" opacity={0.07} />
          <div className="card-body flex flex-col flex-1 justify-between">
            <CardHeader title="Fleet Workload" />
            <div className="flex flex-col items-center justify-center my-auto py-2">
              <GaugeRing value={avgCpu} size={92} color="#4d9bff" label={`${avgCpu}`} sublabel="% CPU" delay={200} />
              <div style={{ fontSize: 12, fontWeight: 600, color: '#efefed', marginTop: 10 }}>Average Fleet Load</div>
              <div style={{ fontSize: 10.5, color: 'rgba(255,255,255,0.4)', marginTop: 2 }}>
                {onlineNodes} Online / {totalNodes} Total ({tasks.length} Queued/Running, {activity.length} Logged)
              </div>
            </div>
            <div style={{ borderTop: '1px solid rgba(255,255,255,0.05)', paddingTop: 10 }}>
              <div className="flex justify-between" style={{ fontSize: 10.5 }}>
                <span style={{ color: 'rgba(255,255,255,0.4)' }}>Database Sync</span>
                <span style={{ fontWeight: 600, color: '#34d399' }}>Supabase Polling</span>
              </div>
            </div>
          </div>
        </motion.div>
      </motion.div>

      <motion.div variants={ctr} initial="hidden" animate="show">
        <motion.div variants={itm} className="card">
          <MeshTexture color="#a855f7" cx="90%" cy="20%" opacity={0.05} />
          <div className="card-body">
            <CardHeader title="Recent Jobs & Offline Queue" action={() => navigate('/users')} actionLabel="Open Tasks →" />

            <div className="grid gap-[8px] px-[7px] pb-[7px] mb-[3px]" style={{ gridTemplateColumns: '100px 0.9fr 1fr 1.3fr 110px 100px', borderBottom: '1px solid rgba(255,255,255,0.06)' }}>
              {['Job ID', 'Domain', 'Action', 'Target Devices', 'Status', 'Created'].map((h) => (
                <div key={h} className="th">{h}</div>
              ))}
            </div>

            {jobs.length === 0 ? (
              <div style={{ padding: '20px 0', textAlign: 'center', fontSize: 11.5, color: 'rgba(255,255,255,0.3)' }}>
                No jobs logged in public.jobs yet.
              </div>
            ) : (
              jobs.map((j, idx) => (
                <div
                  key={j.id || `${j.domain}-${j.action}-${idx}`}
                  className="grid items-center gap-[8px] px-[7px] py-[7px] rounded-[7px] border border-transparent hover:bg-white/[0.02]"
                  style={{ gridTemplateColumns: '100px 0.9fr 1fr 1.3fr 110px 100px' }}
                >
                  <div style={{ fontSize: 10, color: 'rgba(255,255,255,0.5)', fontFamily: 'monospace' }}>
                    {j.id ? `${String(j.id).slice(0, 8)}...` : 'N/A'}
                  </div>

                  <div style={{ fontSize: 11, fontWeight: 600, color: '#60a5fa', fontFamily: 'monospace' }}>
                    {j.domain || 'N/A'}
                  </div>

                  <div style={{ fontSize: 11, color: '#efefed', fontFamily: 'monospace' }}>
                    {j.action || 'N/A'}
                  </div>

                  <div style={{ fontSize: 10.5, color: 'rgba(255,255,255,0.7)', fontFamily: 'monospace' }} className="truncate">
                    {j.target_lab || j.target || 'all'}
                  </div>

                  <div>
                    <StatusBadge status={j.status || 'pending'} />
                  </div>

                  <div style={{ fontSize: 10, color: 'rgba(255,255,255,0.45)' }}>
                    {j.created_at ? new Date(j.created_at).toLocaleTimeString() : 'Recent'}
                  </div>
                </div>
              ))
            )}
          </div>
        </motion.div>
      </motion.div>
    </div>
  );
}