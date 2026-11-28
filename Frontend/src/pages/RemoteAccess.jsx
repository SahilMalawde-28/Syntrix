// src/pages/RemoteAccess.jsx — route: /remote-access
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import PageShell from '../components/layout/PageShell';
import { Card, Chip, Spinner, TerminalOutput } from '../components/ui';
import { Modal, Notice } from '../components/deployments/shared';
import RemoteConsole from '../components/remote/RemoteConsole';
import { listRemoteDevices, prepareHost, prepareStatus } from '../api/remoteAccess';

const ALLOWED = ['hod', 'lab_incharge'];
const POLL_MS = 30000;

export const MonitorIcon = ({ color = 'currentColor', size = 18 }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke={color} strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <rect x="2" y="3" width="20" height="14" rx="2" /><path d="M8 21h8M12 17v4" />
  </svg>
);

export default function RemoteAccess({ profile }) {
  const [devices, setDevices] = useState([]);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [err, setErr] = useState('');
  const [consoleDevice, setConsoleDevice] = useState(null);
  const [prep, setPrep] = useState(null);   // { device, lines, status }
  const pollRef = useRef(null);

  const allowed = profile && ALLOWED.includes(profile.role);

  const load = useCallback(async (quiet = false) => {
    if (!quiet) setRefreshing(true);
    try { setDevices(await listRemoteDevices()); setErr(''); }
    catch (e) { setErr(e.message); }
    finally { setLoading(false); setRefreshing(false); }
  }, []);

  useEffect(() => {
    if (!allowed) return undefined;
    load(true);
    const t = setInterval(() => !consoleDevice && load(true), POLL_MS);
    return () => clearInterval(t);
  }, [allowed, load, consoleDevice]);

  // Lock page scroll while the full-screen console is open
  useEffect(() => {
    if (!consoleDevice) return undefined;
    const prev = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => { document.body.style.overflow = prev; };
  }, [consoleDevice]);

  const refreshOne = async (d) => {
    try {
      const [fresh] = await listRemoteDevices(d.id);
      if (fresh) setDevices((all) => all.map((x) => (x.id === d.id ? fresh : x)));
    } catch (e) { setErr(e.message); }
  };

  // ------------------------------------------------------------ prepare host
  const stopPolling = () => { clearTimeout(pollRef.current); pollRef.current = null; };
  useEffect(() => stopPolling, []);

  const startPrepare = async (device) => {
    setPrep({ device, lines: [], status: 'starting' });
    try {
      await prepareHost(device.id);
    } catch (e) {
      // 409 = already running: just attach to it.
      if (!/already running/i.test(e.message)) {
        setPrep({ device, lines: [`ERROR: ${e.message}`], status: 'failed' });
        return;
      }
    }
    let since = 0;
    const tick = async () => {
      try {
        const r = await prepareStatus(device.id, since);
        since = r.next;
        setPrep((p) => p && p.device.id === device.id
          ? { ...p, lines: [...p.lines, ...r.lines], status: r.status } : p);
        if (r.status === 'running' || r.status === 'idle') { pollRef.current = setTimeout(tick, 1500); return; }
        refreshOne(device);
      } catch (e) {
        setPrep((p) => p && { ...p, lines: [...p.lines, `ERROR: ${e.message}`], status: 'failed' });
      }
    };
    tick();
  };

  const closePrep = () => { stopPolling(); setPrep(null); };

  const closeConsole = () => { setConsoleDevice(null); load(true); };

  // ------------------------------------------------------------ render
  return (
    <PageShell title="Remote Desktop Access" domain="remote" icon={MonitorIcon} color="#4d9bff"
      description="Control any registered Windows or Linux PC from your browser over VNC — nothing to install on your computer">
      {!allowed ? (
        <Card hover={false}><div className="card-body"><Notice tone="err">Remote access is available to the HOD and Lab In-Charge roles only.</Notice></div></Card>
      ) : (
        <>
          <div className="flex items-center gap-2">
            <button className="btn-ghost" onClick={() => load()} disabled={refreshing}>{refreshing ? 'Checking…' : 'Refresh status'}</button>
            <span className="text-[11px] text-white/35">Ports are probed live from the Syntrix server.</span>
          </div>

          {err && <Notice tone="err">{err}</Notice>}

          {loading ? (
            <div className="py-10 flex justify-center"><Spinner /></div>
          ) : devices.length === 0 && !err ? (
            <Notice tone="info">No devices found. Add computers on the Inventory page first.</Notice>
          ) : (
            <div className="grid gap-3" style={{ gridTemplateColumns: 'repeat(auto-fill, minmax(290px, 1fr))' }}>
              {devices.map((d) => (
                <DeviceCard key={d.id} d={d} onRefresh={() => refreshOne(d)} onPrepare={() => startPrepare(d)} onConnect={() => setConsoleDevice(d)} />
              ))}
            </div>
          )}
        </>
      )}

      {prep && (
        <Modal title={`Install VNC on ${prep.device.hostname}`} width="max-w-2xl" onClose={closePrep}
          footer={<button className="btn-ghost" onClick={closePrep}>{prep.status === 'running' || prep.status === 'starting' ? 'Hide (keeps running)' : 'Close'}</button>}>
          <div className="flex items-center gap-2 mb-3">
            {(prep.status === 'running' || prep.status === 'starting') && <Spinner />}
            <Chip variant={prep.status === 'success' ? 'ok' : prep.status === 'failed' ? 'err' : 'run'}>
              {prep.status === 'success' ? 'Ready' : prep.status === 'failed' ? 'Failed' : 'Running Ansible…'}
            </Chip>
          </div>
          <TerminalOutput lines={prep.lines} height={300} title="setup_remote_access.yml" />
        </Modal>
      )}

      {/* Rendered in a portal on <body> so no parent transform/filter/overflow
          can shrink it: it always covers the entire browser window. */}
      {consoleDevice && createPortal(
        <div
          style={{
            position: 'fixed', top: 0, left: 0, right: 0, bottom: 0,
            width: '100vw', height: '100vh',
            zIndex: 99999, background: '#000',
            display: 'flex', flexDirection: 'column', overflow: 'hidden',
          }}
        >
          <div style={{ flex: 1, minHeight: 0, width: '100%', height: '100%' }}>
            <RemoteConsole device={consoleDevice} onClose={closeConsole} />
          </div>
        </div>,
        document.body
      )}
    </PageShell>
  );
}

function DeviceCard({ d, onRefresh, onPrepare, onConnect }) {
  const port = d.remote_port || 5900;
  const ready = d.is_port_open;
  return (
    <Card hover={false}>
      <div className="card-body" style={{ padding: 16 }}>
        <div className="flex items-start justify-between gap-2 mb-2">
          <div className="min-w-0">
            <div className="text-[13px] font-semibold text-white truncate">{d.hostname}</div>
            <div className="text-[11px] text-white/35 font-mono">{d.ip_address}</div>
          </div>
          <Chip variant={d.os_type === 'windows' ? 'run' : 'purple'}>{d.os_type === 'windows' ? 'Windows' : 'Linux'}</Chip>
        </div>

        <div className="flex flex-wrap items-center gap-2 mb-3">
          <span className="text-[10px] font-bold px-2 py-[2px] rounded-full font-mono" style={{ background: 'rgba(255,255,255,0.06)', color: 'rgba(255,255,255,0.6)' }}>
            VNC :{port}
          </span>
          {ready
            ? <Chip variant="ok">Port {port} Open</Chip>
            : <Chip variant="warn">Needs Setup</Chip>}
        </div>

        <div className="flex gap-2 flex-wrap">
          <button className="btn-accent" disabled={!ready} onClick={onConnect}
            title={ready ? '' : `Port ${port} is closed — use Prepare Host (Install VNC) first`}>Connect Desktop</button>
          <button className="btn-ghost" onClick={onPrepare}>Prepare Host (Install VNC)</button>
          <button className="btn-ghost" onClick={onRefresh}>Refresh Status</button>
        </div>
      </div>
    </Card>
  );
}