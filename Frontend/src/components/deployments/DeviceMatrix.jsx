// src/components/deployments/DeviceMatrix.jsx
// Device inventory + selection matrix (wizard step 4). Reads the existing
// `devices` table; RLS already limits an In-Charge to their own laboratory.
import React, { useMemo, useState } from 'react';
import { Select, StatusDot } from '../ui';


export default function DeviceMatrix({ devices, targetOs, selected, onChange, isHod, labScope, onLabScope, labs }) {
  const [q, setQ] = useState('');
  const [osF, setOsF] = useState('target');     // target | all | windows | linux
  const [stF, setStF] = useState('all');        // all | online | offline

  const inScope = useMemo(
    () => devices.filter((d) => (!isHod || labScope === 'all' || d.lab_id === labScope)),
    [devices, isHod, labScope],
  );
  const visible = useMemo(() => inScope.filter((d) => {
    if (osF === 'target' && d.os_type !== targetOs) return false;
    if (['windows', 'linux'].includes(osF) && d.os_type !== osF) return false;
    if (stF === 'online' && !d.is_online) return false;
    if (stF === 'offline' && d.is_online) return false;
    if (q && !`${d.hostname} ${d.ip_address}`.toLowerCase().includes(q.toLowerCase())) return false;
    return true;
  }), [inScope, osF, stF, q, targetOs]);

  const eligible = (d) => d.os_type === targetOs;
  const sel = new Set(selected);
  const toggle = (h) => { const n = new Set(sel); n.has(h) ? n.delete(h) : n.add(h); onChange([...n]); };
  const eligibleVisible = visible.filter(eligible);
  const allVisibleSelected = eligibleVisible.length > 0 && eligibleVisible.every((d) => sel.has(d.hostname));
  const wholeLab = inScope.filter(eligible);

  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap items-end gap-2">
        {isHod && (
          <div style={{ minWidth: 150 }}>
            <Select label="Laboratory" value={labScope} onChange={(e) => { onLabScope(e.target.value); onChange([]); }}>
              <option value="all">All laboratories</option>
              {labs.map((l) => <option key={l} value={l}>{l}</option>)}
            </Select>
          </div>
        )}
        <div style={{ minWidth: 180, flex: 1 }}>
          <label style={{ display: 'block', fontSize: 10.5, fontWeight: 500, color: 'rgba(255,255,255,0.38)', marginBottom: 5 }}>Search</label>
          <input className="inp" placeholder="hostname or IP" value={q} onChange={(e) => setQ(e.target.value)} />
        </div>
        <div style={{ minWidth: 130 }}>
          <Select label="OS" value={osF} onChange={(e) => setOsF(e.target.value)}>
            <option value="target">Matching target ({targetOs})</option>
            <option value="all">All</option><option value="windows">Windows</option><option value="linux">Linux</option>
          </Select>
        </div>
        <div style={{ minWidth: 110 }}>
          <Select label="Status" value={stF} onChange={(e) => setStF(e.target.value)}>
            <option value="all">All</option><option value="online">Online</option><option value="offline">Offline</option>
          </Select>
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <button className="btn-ghost" onClick={() => onChange(wholeLab.map((d) => d.hostname))}>
          Select entire {isHod && labScope === 'all' ? 'inventory' : 'lab'} ({wholeLab.length} {targetOs})
        </button>
        <button className="btn-ghost" onClick={() => onChange(wholeLab.filter((d) => d.is_online).map((d) => d.hostname))}>
          Online only ({wholeLab.filter((d) => d.is_online).length})
        </button>
        <button className="btn-ghost" onClick={() => onChange([])} disabled={!selected.length}>Clear</button>
        <span className="text-[11px] text-white/40 ml-auto">{selected.length} selected</span>
      </div>

      <div className="rounded-lg overflow-hidden" style={{ border: '1px solid rgba(255,255,255,0.07)', maxHeight: 340, overflowY: 'auto' }}>
        <table className="w-full text-left border-collapse text-xs">
          <thead className="sticky top-0 z-10" style={{ background: '#111113' }}>
            <tr className="th">
              <th className="py-2 px-3 w-8">
                <input type="checkbox" className="accent-[#17c97c]" checked={allVisibleSelected} aria-label="Select all visible"
                  onChange={(e) => {
                    const v = new Set(sel);
                    eligibleVisible.forEach((d) => (e.target.checked ? v.add(d.hostname) : v.delete(d.hostname)));
                    onChange([...v]);
                  }} />
              </th>
              <th className="py-2 px-3">Hostname</th><th className="py-2 px-3">IP address</th>
              <th className="py-2 px-3">OS</th><th className="py-2 px-3">Lab</th><th className="py-2 px-3">Status</th>
            </tr>
          </thead>
          <tbody>
            {visible.length === 0 && (
              <tr><td colSpan={6} className="py-8 text-center text-white/30">No devices match these filters.</td></tr>
            )}
            {visible.map((d) => {
              const ok = eligible(d);
              return (
                <tr key={d.id} className="border-t" style={{ borderColor: 'rgba(255,255,255,0.05)', opacity: ok ? 1 : 0.4 }}
                  title={ok ? '' : `This deployment targets ${targetOs}`}>
                  <td className="py-2 px-3">
                    <input type="checkbox" className="accent-[#17c97c]" disabled={!ok} checked={sel.has(d.hostname)}
                      onChange={() => toggle(d.hostname)} aria-label={`Select ${d.hostname}`} />
                  </td>
                  <td className="py-2 px-3 font-mono text-white">{d.hostname}</td>
                  <td className="py-2 px-3 font-mono" style={{ color: '#17c97c' }}>{d.ip_address}</td>
                  <td className="py-2 px-3 capitalize text-white/70">{d.os_type}</td>
                  <td className="py-2 px-3 text-white/50">{d.lab_id || '—'}</td>
                  <td className="py-2 px-3">
                    <span className="inline-flex items-center gap-2 text-white/70">
                      <StatusDot status={d.is_online ? 'online' : 'off'} />{d.is_online ? 'Online' : 'Offline'}
                    </span>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}
