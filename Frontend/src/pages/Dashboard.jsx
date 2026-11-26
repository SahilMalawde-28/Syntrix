// src/pages/Dashboard.jsx
import React, { useEffect, useState, useCallback, useRef } from 'react';
import { motion } from 'framer-motion';
import { useNavigate } from 'react-router-dom';
import { CardHeader, StatusDot, Chip, CountUp, ProgressBar, MeshTexture } from '../components/ui';
import GaugeRing from '../components/ui/GaugeRing';
import * as api from '../api/client';

function TooltipBox({ active, payload, label }) {
  if (!active || !payload?.length) return null;
  return (
    <div style={{ background: '#1a1a1d', border: '1px solid rgba(255,255,255,0.08)', borderRadius: 8, padding: '9px 11px', fontSize: 11 }}>
      <div style={{ color: 'rgba(255,255,255,0.45)', marginBottom: 5 }}>{label}</div>
      {payload.map(p => (
        <div key={p.name} style={{ display: 'flex', alignItems: 'center', gap: 6, marginBottom: 2 }}>
          <div style={{ width: 8, height: 8, borderRadius: 2, background: p.color }} />
          <span style={{ color: 'rgba(255,255,255,0.45)' }}>{p.name}:</span>
          <span style={{ fontWeight: 600, color: '#efefed', marginLeft: 'auto', paddingLeft: 8 }}>{p.value}</span>
        </div>
      ))}
    </div>
  );
}

const ctr = { hidden: {}, show: { transition: { staggerChildren: 0.05 } } };
const itm = { hidden: { opacity: 0, y: 7 }, show: { opacity: 1, y: 0, transition: { duration: 0.25, ease: 'easeOut' } } };

function numberOrNull(value) {
  if (value === null || value === undefined || value === '') return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

export default function Dashboard() {
  const navigate = useNavigate();

  const [nodes, setNodes] = useState([]);
  const [activity, setActivity] = useState([]);
  const [tasks, setTasks] = useState([]);
  const [lastSynced, setLastSynced] = useState(null);
  const [loading, setLoading] = useState(true);
  const [executing, setExecuting] = useState(false);
  const refreshVersion = useRef(0);
  const telemetryInFlight = useRef(false);

  // The dashboard only reads persisted state. Telemetry runs are queued by an
  // explicit user action below, then this same read path reflects the result.
  const loadDashboardState = useCallback(async () => {
    const requestVersion = ++refreshVersion.current;
    setLoading(true);
    try {
      const [devicesResult, jobsResult] = await Promise.all([
        api.supabase
          .from('devices')
          .select('hostname, ip_address, os_type, is_online, cpu_percent, ram_percent, disk_percent, last_seen')
          .order('hostname'),
        api.supabase
          .from('jobs')
          .select('domain, action, target, status, created_at, started_at, finished_at')
          .order('created_at', { ascending: false })
          .limit(15),
      ]);

      if (devicesResult.error) throw new Error(devicesResult.error.message);
      if (jobsResult.error) throw new Error(jobsResult.error.message);
      if (requestVersion !== refreshVersion.current) return;

      const devices = devicesResult.data || [];
      const jobs = jobsResult.data || [];
      setNodes(devices.map((device) => ({
        name: device.hostname,
        ip: device.ip_address,
        os: device.os_type === 'windows' ? 'Windows' : 'Linux',
        status: device.is_online ? 'online' : 'off',
        cpu: numberOrNull(device.cpu_percent),
        memory: numberOrNull(device.ram_percent),
        disk: numberOrNull(device.disk_percent),
      })));
      setActivity(jobs.map((job) => ({
        type: job.status === 'completed' ? 'ok' : 'err',
        status: job.status,
        title: `${job.domain} ${job.action}`,
        host: job.target,
        time: job.finished_at || job.started_at || job.created_at,
      })));
      setTasks(jobs
        .filter((job) => ['pending', 'running', 'partial'].includes(job.status))
        .map((job) => ({
          name: `${job.domain} ${job.action}`,
          host: job.target,
          status: job.status,
        })));

      const latestTelemetry = devices
        .map((device) => device.last_seen)
        .filter(Boolean)
        .sort()
        .at(-1);
      setLastSynced(latestTelemetry ? new Date(latestTelemetry).toLocaleTimeString() : null);
    } catch (err) {
      if (requestVersion === refreshVersion.current) {
        console.error('Error loading dashboard state:', err);
      }
    } finally {
      if (requestVersion === refreshVersion.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadDashboardState();
    const interval = setInterval(loadDashboardState, 15000);
    return () => {
      clearInterval(interval);
      refreshVersion.current += 1;
    };
  }, [loadDashboardState]);

  const triggerTelemetry = useCallback(async () => {
    if (telemetryInFlight.current) return;
    telemetryInFlight.current = true;
    setExecuting(true);
    try {
      await api.runAutomation('telemetry', 'get-stats', { target: 'all' });
    } catch (err) {
      console.error('Error running telemetry:', err);
    } finally {
      telemetryInFlight.current = false;
      setExecuting(false);
      loadDashboardState();
    }
  }, [loadDashboardState]);

  // ── Derived Fleet Metrics ─────────────────────────────────────────────────
  const totalNodes = nodes.length;
  const onlineNodes = nodes.filter(n => n.status === 'online' || n.status === 'ok').length;
  const warnNodes = nodes.filter(n => n.status === 'warn').length;
  const offNodes = nodes.filter(n => n.status === 'off' || n.status === 'unreachable').length;

  const validCpuNodes = nodes.filter(n => typeof n.cpu === 'number');
  const avgCpu = validCpuNodes.length > 0 
    ? Math.round(validCpuNodes.reduce((acc, curr) => acc + curr.cpu, 0) / validCpuNodes.length)
    : 0;

  const healthPercentage = totalNodes > 0 ? Math.round((onlineNodes / totalNodes) * 100) : 0;

  return (
    <div className="page-enter flex-1 overflow-y-auto" style={{ padding: '18px 20px', display: 'flex', flexDirection: 'column', gap: 14 }}>

      {/* Top Header: Summary & Sync Controls */}
      <div className="flex items-center justify-between px-1">
        <div>
          <h1 style={{ fontSize: 18, fontWeight: 700, color: '#efefed', letterSpacing: '-0.02em', margin: 0 }}>
            Automation & Infrastructure Operations
          </h1>
          <p style={{ fontSize: 11, color: 'rgba(255,255,255,0.4)', margin: '2px 0 0 0' }}>
            Real-time telemetry and task execution monitoring across active inventory
          </p>
        </div>

        {/* Sync Controls */}
        <div className="flex items-center gap-3">
          <div style={{ fontSize: 10.5, color: 'rgba(255,255,255,0.35)', textAlign: 'right' }}>
            <div>Last Sync: <span style={{ color: '#efefed', fontWeight: 600 }}>{lastSynced || 'Syncing...'}</span></div>
            <div style={{ fontSize: 9.5 }}>Auto-poll: 15s</div>
          </div>

          <button
            onClick={triggerTelemetry}
            disabled={loading || executing}
            className="flex items-center gap-2 px-3 py-1.5 rounded-[7px] border cursor-pointer transition-all"
            style={{
              background: loading || executing ? 'rgba(255,255,255,0.03)' : 'rgba(77,155,255,0.12)',
              borderColor: 'rgba(77,155,255,0.3)',
              color: '#4d9bff',
              fontSize: 11,
              fontWeight: 600,
            }}
          >
            <span style={{ display: 'inline-block', transform: loading ? 'rotate(360deg)' : 'none', transition: 'transform 0.8s linear' }}>
              🔄
            </span>
            {executing ? 'Syncing...' : 'Sync Now'}
          </button>
        </div>
      </div>

      {/* KPI Cards */}
      <motion.div className="grid gap-[12px]" style={{ gridTemplateColumns: 'repeat(4, 1fr)' }} variants={ctr} initial="hidden" animate="show">
        {[
          { label: 'Total Managed Nodes', value: totalNodes, sub: 'Inventory Total', color: '#4d9bff', icon: '🖥' },
          { label: 'Online & Reachable', value: onlineNodes, sub: `${healthPercentage}% Healthy`, color: '#17c97c', icon: '📡' },
          { label: 'Degraded / Warnings', value: warnNodes, sub: 'Requires Review', color: '#f0a020', icon: '⚠️' },
          { label: 'Unreachable / Failed', value: offNodes, sub: 'Offline Hosts', color: '#e05555', icon: '❌' },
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
                <CountUp value={k.value} style={{ fontSize: 24, fontWeight: 700, letterSpacing: '-0.06em', lineHeight: 1, color: k.color }} />
              </div>
            </div>
          </motion.div>
        ))}
      </motion.div>

      {/* Row 2: Live Node Health Table | Fleet Gauge */}
      <motion.div className="grid gap-[12px]" style={{ gridTemplateColumns: '2fr 1fr' }} variants={ctr} initial="hidden" animate="show">

        {/* Live Host Health Table */}
        <motion.div variants={itm} className="card">
          <MeshTexture color="#4d9bff" cx="90%" cy="20%" opacity={0.07} />
          <div className="card-body">
            <CardHeader title="Host Health & Performance Telemetry" action={() => navigate('/inventory')} actionLabel="Full Inventory →" />
            
            <div className="grid gap-[8px] px-[7px] pb-[7px] mb-[3px]" style={{ gridTemplateColumns: '1fr 110px 80px 70px', borderBottom: '1px solid rgba(255,255,255,0.045)' }}>
              {['Hostname / Target', 'IP Address', 'Health Status', 'CPU Load'].map(h => (
                <div key={h} className="th">{h}</div>
              ))}
            </div>

            {loading && nodes.length === 0 ? (
              <div style={{ padding: '24px 0', textAlign: 'center', fontSize: 12, color: 'rgba(255,255,255,0.3)' }}>
                Fetching live host states...
              </div>
            ) : nodes.length === 0 ? (
              <div style={{ padding: '24px 0', textAlign: 'center', fontSize: 12, color: 'rgba(255,255,255,0.3)' }}>
                No active inventory nodes loaded.
              </div>
            ) : (
              nodes.map((n) => (
                <div
                  key={n.name}
                  className="grid items-center gap-[8px] px-[7px] py-[7px] rounded-[7px] border border-transparent"
                  style={{ gridTemplateColumns: '1fr 110px 80px 70px' }}
                >
                  <div className="flex items-center gap-[7px]">
                    <StatusDot status={n.status} />
                    <span style={{ fontSize: 11.5, fontWeight: 500, color: n.status === 'off' ? 'rgba(255,255,255,0.3)' : '#efefed', fontFamily: 'monospace' }}>
                      {n.name}
                    </span>
                  </div>
                  <div style={{ fontSize: 11, color: 'rgba(255,255,255,0.4)', fontFamily: 'monospace' }}>{n.ip || 'N/A'}</div>
                  <div>
                    <span style={{
                      fontSize: 9.5, fontWeight: 600, padding: '2px 6px', borderRadius: 4,
                      background: n.status === 'online' || n.status === 'ok' ? 'rgba(23,201,124,0.1)' : n.status === 'warn' ? 'rgba(240,160,32,0.1)' : 'rgba(224,85,85,0.1)',
                      color: n.status === 'online' || n.status === 'ok' ? '#17c97c' : n.status === 'warn' ? '#f0a020' : '#e05555'
                    }}>
                      {(n.status || 'OFFLINE').toUpperCase()}
                    </span>
                  </div>
                  <div>
                    {n.cpu !== null ? (
                      <>
                        <div style={{ fontSize: 9.5, textAlign: 'right', marginBottom: 2, color: n.cpu > 80 ? '#e05555' : 'rgba(255,255,255,0.4)' }}>{n.cpu}%</div>
                        <ProgressBar value={n.cpu} height={3} />
                      </>
                    ) : <span style={{ fontSize: 10, color: 'rgba(255,255,255,0.2)' }}>N/A</span>}
                  </div>
                </div>
              ))
            )}
          </div>
        </motion.div>

        {/* Fleet Workload Ring Gauge */}
        <motion.div variants={itm} className="card flex flex-col">
          <MeshTexture color="#17c97c" cx="85%" cy="25%" opacity={0.07} />
          <div className="card-body flex flex-col flex-1 justify-between">
            <CardHeader title="Fleet Workload" />
            
            <div className="flex flex-col items-center justify-center my-auto py-2">
              <GaugeRing value={avgCpu} size={92} color="#4d9bff" label={`${avgCpu}`} sublabel="% CPU" delay={200} />
              <div style={{ fontSize: 12, fontWeight: 600, color: '#efefed', marginTop: 10 }}>Average CPU Load</div>
              <div style={{ fontSize: 10.5, color: 'rgba(255,255,255,0.3)', marginTop: 2 }}>{nodes.length} Active Targets</div>
            </div>

            <div style={{ borderTop: '1px solid rgba(255,255,255,0.05)', paddingTop: 10 }}>
              <div className="flex justify-between" style={{ fontSize: 10.5 }}>
                <span style={{ color: 'rgba(255,255,255,0.4)' }}>Automated Telemetry Agent</span>
                <span style={{ fontWeight: 600, color: '#17c97c' }}>Active Polling</span>
              </div>
            </div>
          </div>
        </motion.div>
      </motion.div>

      {/* Row 3: Executed Playbook History Audit & Queue */}
      <motion.div className="grid gap-[12px]" style={{ gridTemplateColumns: '1.4fr 1fr' }} variants={ctr} initial="hidden" animate="show">

        {/* Executed Playbooks Audit Table */}
        <motion.div variants={itm} className="card">
          <MeshTexture color="#a07ee8" cx="85%" cy="20%" opacity={0.06} />
          <div className="card-body">
            <CardHeader title="Executed Playbook History (CSV Audit)" />

            <div className="grid gap-[8px] px-[7px] pb-[7px] mb-[3px]" style={{ gridTemplateColumns: '1fr 100px 80px 70px', borderBottom: '1px solid rgba(255,255,255,0.045)' }}>
              {['Executed Playbook', 'Target Host', 'Status', 'Time'].map(h => (
                <div key={h} className="th">{h}</div>
              ))}
            </div>

            {activity.length === 0 ? (
              <div style={{ padding: '20px 0', textAlign: 'center', fontSize: 11, color: 'rgba(255,255,255,0.3)' }}>
                No executed playbook runs recorded yet in CSV.
              </div>
            ) : (
              activity.slice(0, 5).map((act, i) => {
                const isSuccess = act.type === 'ok' || act.status === 'ok' || act.status === 'SUCCESS';
                return (
                  <div
                    key={i}
                    className="grid items-center gap-[8px] px-[7px] py-[7px] rounded-[7px] border border-transparent"
                    style={{ gridTemplateColumns: '1fr 100px 80px 70px' }}
                  >
                    <div className="flex items-center gap-[6px] overflow-hidden">
                      <span style={{ fontSize: 11, fontWeight: 500, color: '#efefed', fontFamily: 'monospace', textOverflow: 'ellipsis', overflow: 'hidden', whiteSpace: 'nowrap' }}>
                        {act.title || act.playbook || 'playbook.yml'}
                      </span>
                    </div>
                    <div style={{ fontSize: 10.5, color: 'rgba(255,255,255,0.35)', fontFamily: 'monospace' }}>
                      {act.host || act.target || 'localhost'}
                    </div>
                    <div>
                      <Chip variant={isSuccess ? 'ok' : 'err'}>
                        {isSuccess ? 'SUCCESS' : 'FAILED'}
                      </Chip>
                    </div>
                    <div style={{ fontSize: 9.5, color: 'rgba(255,255,255,0.25)' }}>
                      {act.time || 'Just now'}
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </motion.div>

        {/* Pending Playbook Queue */}
        <motion.div variants={itm} className="card">
          <div className="card-body">
            <CardHeader title="Pending Execution Queue" />
            <div className="flex flex-col gap-[6px]">
              {tasks.length === 0 ? (
                <div style={{ padding: '20px 0', textAlign: 'center', fontSize: 11, color: 'rgba(255,255,255,0.3)' }}>
                  No pending playbooks in queue.
                </div>
              ) : (
                tasks.map((t, i) => (
                  <div key={i} className="flex items-center gap-[8px] px-[9px] py-[7px] rounded-[7px] border" style={{ background: 'rgba(255,255,255,0.018)', borderColor: 'rgba(255,255,255,0.055)' }}>
                    <StatusDot status={t.status === 'ok' ? 'online' : 'warn'} />
                    <span style={{ flex: 1, fontSize: 11, fontWeight: 500, color: '#efefed', fontFamily: 'monospace' }}>{t.name}</span>
                    <span style={{ fontSize: 10, color: 'rgba(255,255,255,0.3)' }}>{t.host}</span>
                    <Chip variant={t.status === 'ok' ? 'ok' : 'warn'}>{(t.status || 'PENDING').toUpperCase()}</Chip>
                  </div>
                ))
              )}
            </div>
          </div>
        </motion.div>

      </motion.div>
    </div>
  );
}
