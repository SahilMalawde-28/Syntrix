import React, { useState, useEffect, useCallback } from 'react';
import { motion, AnimatePresence } from 'framer-motion';
import { supabase } from '../api/client';

const INV_UI_KEY = 'syntrix_inventory_ui_v3';

function readInvUi() {
  try {
    const raw = sessionStorage.getItem(INV_UI_KEY);
    return raw ? JSON.parse(raw) : {};
  } catch {
    return {};
  }
}

function writeInvUi(next) {
  try {
    sessionStorage.setItem(INV_UI_KEY, JSON.stringify(next));
  } catch {
    // Ignore storage errors
  }
}

export default function InventoryPage() {
  const savedUi = readInvUi();

  const [tab, setTab] = useState(savedUi.tab || 'devices');
  const [devices, setDevices] = useState([]);
  const [isLoading, setIsLoading] = useState(true);
  const [outputLines, setOutputLines] = useState(savedUi.outputLines || ['[Inventory DB] Connected to Supabase devices table.']);

  const [selectedGroup, setSelectedGroup] = useState(savedUi.selectedGroup || 'ALL');
  const [searchTerm, setSearchTerm] = useState(savedUi.searchTerm || '');
  const [dbError, setDbError] = useState(null);

  const [showAddHostModal, setShowAddHostModal] = useState(false);
  const [showAssignGroupModal, setShowAssignGroupModal] = useState(null);

  const [newHostAlias, setNewHostAlias] = useState(savedUi.newHostAlias || '');
  const [newHostMac, setNewHostMac] = useState(savedUi.newHostMac || '');
  const [newHostIp, setNewHostIp] = useState(savedUi.newHostIp || '');
  const [newHostOs, setNewHostOs] = useState(savedUi.newHostOs || 'linux');
  const [newHostLab, setNewHostLab] = useState(savedUi.newHostLab || 'lab_1');
  const [newHostGroup, setNewHostGroup] = useState(savedUi.newHostGroup || 'linux_hosts');
  const [targetGroupInput, setTargetGroupInput] = useState(savedUi.targetGroupInput || '');

  useEffect(() => {
    writeInvUi({
      tab,
      outputLines,
      selectedGroup,
      searchTerm,
      newHostAlias,
      newHostMac,
      newHostIp,
      newHostOs,
      newHostLab,
      newHostGroup,
      targetGroupInput,
    });
  }, [tab, outputLines, selectedGroup, searchTerm, newHostAlias, newHostMac, newHostIp, newHostOs, newHostLab, newHostGroup, targetGroupInput]);

  function appendLog(msg) {
    setOutputLines((prev) => [...prev, `[${new Date().toLocaleTimeString()}] ${msg}`].slice(-80));
  }

  const loadDevicesFromSupabase = useCallback(async () => {
    setIsLoading(true);
    setDbError(null);
    try {
      const { data, error } = await supabase
        .from('devices')
        .select('*')
        .order('hostname');

      if (error) throw new Error(error.message);

      const normalized = (data || []).map((row) => {
        const defaultGrp = (row.os_type || '').toLowerCase() === 'windows' ? 'windows_hosts' : 'linux_hosts';
        const groups = Array.isArray(row.groups) && row.groups.length > 0 ? row.groups : [defaultGrp];
        return { ...row, groups };
      });

      setDevices(normalized);
      appendLog(`Loaded ${normalized.length} device(s) from Supabase.`);
    } catch (err) {
      setDbError(`Supabase read error: ${err.message}`);
      appendLog(`Error loading devices: ${err.message}`);
    } finally {
      setIsLoading(false);
    }
  }, []);

  useEffect(() => {
    loadDevicesFromSupabase();
    const interval = setInterval(loadDevicesFromSupabase, 15000);
    return () => clearInterval(interval);
  }, [loadDevicesFromSupabase]);

  const allGroups = [
    'ALL',
    ...new Set(devices.flatMap((d) => d.groups || [])),
  ];

  async function handleAddDevice(e) {
    e.preventDefault();
    if (!newHostAlias.trim() || !newHostIp.trim()) return;

    const hostname = newHostAlias.trim();
    const osType = newHostOs === 'windows' ? 'windows' : 'linux';
    const defaultGroup = osType === 'windows' ? 'windows_hosts' : 'linux_hosts';
    const userGroups = newHostGroup.split(/[;,]/).map((g) => g.trim()).filter(Boolean);
    const finalGroups = userGroups.length > 0 ? Array.from(new Set(userGroups)) : [defaultGroup];

    try {
      const { error } = await supabase.from('devices').upsert(
        {
          hostname,
          ip_address: newHostIp.trim(),
          mac_address: newHostMac.trim() || null,
          os_type: osType,
          lab_id: newHostLab.trim() || 'lab_1',
          groups: finalGroups,
          is_online: false,
        },
        { onConflict: 'hostname' }
      );

      if (error) throw new Error(error.message);

      appendLog(`Saved '${hostname}' (${newHostIp.trim()}) into Supabase devices table.`);
      setNewHostAlias('');
      setNewHostMac('');
      setNewHostIp('');
      setNewHostOs('linux');
      setNewHostGroup('linux_hosts');
      setShowAddHostModal(false);
      await loadDevicesFromSupabase();
    } catch (err) {
      setDbError(`Failed to save device: ${err.message}`);
      appendLog(`Save failed for '${hostname}': ${err.message}`);
    }
  }

  async function handleAssignToGroup(device) {
    if (!targetGroupInput.trim()) return;
    const groupsToAdd = targetGroupInput.split(/[;,]/).map((g) => g.trim()).filter(Boolean);
    if (groupsToAdd.length === 0) return;

    const updatedGroups = Array.from(new Set([...(device.groups || []), ...groupsToAdd]));
    try {
      const { error } = await supabase
        .from('devices')
        .update({ groups: updatedGroups })
        .eq('id', device.id);

      if (error) throw new Error(error.message);

      appendLog(`Assigned '${device.hostname}' to [${groupsToAdd.join(', ')}].`);
      setTargetGroupInput('');
      setShowAssignGroupModal(null);
      await loadDevicesFromSupabase();
    } catch (err) {
      setDbError(`Group update failed: ${err.message}`);
    }
  }

  async function handleRemoveFromGroup(device, groupToRemove) {
    let updatedGroups = (device.groups || []).filter((g) => g !== groupToRemove);
    if (updatedGroups.length === 0) {
      updatedGroups = [(device.os_type || '').toLowerCase() === 'windows' ? 'windows_hosts' : 'linux_hosts'];
    }
    try {
      const { error } = await supabase
        .from('devices')
        .update({ groups: updatedGroups })
        .eq('id', device.id);

      if (error) throw new Error(error.message);

      appendLog(`Removed '${device.hostname}' from '${groupToRemove}'.`);
      await loadDevicesFromSupabase();
    } catch (err) {
      setDbError(`Group update failed: ${err.message}`);
    }
  }

  async function handleDeleteDevice(device) {
    try {
      const { error } = await supabase
        .from('devices')
        .delete()
        .eq('id', device.id);

      if (error) throw new Error(error.message);

      appendLog(`Deleted '${device.hostname}' from Supabase devices table.`);
      await loadDevicesFromSupabase();
    } catch (err) {
      setDbError(`Delete failed: ${err.message}`);
    }
  }

  const filteredDevices = devices.filter((d) => {
    const q = searchTerm.toLowerCase();
    const matchesSearch =
      (d.hostname || '').toLowerCase().includes(q) ||
      (d.ip_address || '').toLowerCase().includes(q) ||
      (d.mac_address || '').toLowerCase().includes(q) ||
      (d.lab_id || '').toLowerCase().includes(q);
    const matchesGroup = selectedGroup === 'ALL' || (d.groups && d.groups.includes(selectedGroup));
    return matchesSearch && matchesGroup;
  });

  return (
    <div className="page-enter flex-1 overflow-y-auto p-6 w-full flex flex-col gap-5 text-white font-sans">
      <div className="flex flex-col md:flex-row md:items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold tracking-wide text-purple-400 flex items-center gap-2">
            <span>🗂️</span> Database Device Inventory
          </h1>
          <p className="text-xs text-white/50 mt-0.5">
            Controls the Supabase <code className="text-purple-300">devices</code> table directly without touching <code className="text-white/70">hosts.ini</code>.
          </p>
        </div>

        <div className="flex items-center gap-2 flex-wrap">
          <div className="flex gap-2 mr-2" role="tablist">
            {[
              ['devices', `Devices (${filteredDevices.length})`],
              ['console', `DB Activity Log (${outputLines.length})`],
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

          <button
            onClick={loadDevicesFromSupabase}
            className="btn-ghost px-3 py-2 rounded-lg text-xs font-medium"
            title="Reload devices from Supabase"
          >
            🔄 Reload DB
          </button>

          <button
            onClick={() => setShowAddHostModal(true)}
            className="btn-accent px-4 py-2 rounded-lg text-xs font-semibold flex items-center gap-1.5"
          >
            <span>➕</span> Add Device to DB
          </button>
        </div>
      </div>

      {dbError && (
        <div className="bg-red-500/10 border border-red-500/30 rounded-xl p-3 text-xs text-red-300 flex items-center justify-between">
          <span>⚠️ {dbError}</span>
          <button onClick={() => setDbError(null)} className="text-white/50 hover:text-white">✕</button>
        </div>
      )}

      {tab === 'devices' ? (
        <>
          <div className="card">
            <div className="card-body flex flex-col md:flex-row items-center justify-between gap-4">
              <div className="flex items-center gap-1.5 overflow-x-auto w-full md:w-auto pb-2 md:pb-0 scrollbar-none">
                <span className="text-xs text-white/40 font-mono mr-1">Groups:</span>
                {allGroups.map((grp) => (
                  <button
                    key={grp}
                    onClick={() => setSelectedGroup(grp)}
                    className={`px-3 py-1.5 rounded-lg text-xs font-mono transition-all whitespace-nowrap ${
                      selectedGroup === grp
                        ? 'bg-purple-600 text-white font-semibold shadow-md'
                        : 'bg-white/5 text-white/60 hover:bg-white/10 hover:text-white'
                    }`}
                  >
                    [{grp}]
                  </button>
                ))}
              </div>

              <input
                type="text"
                placeholder="🔍 Search hostname, IP, lab, or MAC..."
                value={searchTerm}
                onChange={(e) => setSearchTerm(e.target.value)}
                className="bg-black/40 border border-white/15 rounded-lg px-3 py-1.5 text-xs text-white placeholder-white/30 focus:outline-none focus:border-purple-500 w-full md:w-64 font-mono"
              />
            </div>
          </div>

          <motion.div className="card" whileHover={{ y: -1 }}>
            <div className="card-body flex flex-col gap-3">
              <div className="flex items-center justify-between border-b border-white/10 pb-3">
                <h2 className="text-sm font-semibold text-white/90">Supabase Managed Devices</h2>
                <span className="text-xs font-mono text-white/40">{filteredDevices.length} Device(s)</span>
              </div>

              {isLoading && devices.length === 0 ? (
                <div className="py-12 text-center text-white/40 text-xs font-mono">Loading devices from Supabase...</div>
              ) : filteredDevices.length === 0 ? (
                <div className="py-12 text-center text-white/30 text-xs border border-dashed border-white/10 rounded-lg flex flex-col items-center justify-center gap-2">
                  <span>No devices found in Supabase for &apos;[{selectedGroup}]&apos;.</span>
                  <span className="text-purple-400 font-medium">Click &quot;Add Device to DB&quot; to register one.</span>
                </div>
              ) : (
                <div className="block max-h-[460px] overflow-y-auto overflow-x-auto rounded-lg border border-white/10 bg-black/30">
                  <table className="w-full text-left border-collapse text-xs relative">
                    <thead className="sticky top-0 bg-neutral-900 text-white/50 font-medium z-10">
                      <tr className="border-b border-white/10">
                        <th className="py-2.5 px-3 bg-neutral-900">Hostname</th>
                        <th className="py-2.5 px-3 bg-neutral-900">IP Address</th>
                        <th className="py-2.5 px-3 bg-neutral-900">Status / OS</th>
                        <th className="py-2.5 px-3 bg-neutral-900">Live Telemetry</th>
                        <th className="py-2.5 px-3 bg-neutral-900">Lab & Groups</th>
                        <th className="py-2.5 px-3 bg-neutral-900 text-right">Actions</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-white/5">
                      {filteredDevices.map((dev) => {
                        const isOnline = Boolean(dev.is_online);

                        return (
                          <tr key={dev.id || dev.hostname} className="hover:bg-white/[0.02] transition-colors">
                            <td className="py-2.5 px-3 font-semibold text-white font-mono flex items-center gap-2">
                              <span className={`w-2 h-2 rounded-full ${isOnline ? 'bg-emerald-400 animate-pulse' : 'bg-red-500'}`}></span>
                              {dev.hostname}
                            </td>
                            <td className="py-2.5 px-3 font-mono text-emerald-400">{dev.ip_address}</td>
                            <td className="py-2.5 px-3">
                              <div className="flex items-center gap-1.5">
                                <span className={`px-2 py-0.5 rounded text-[10px] font-mono font-semibold ${
                                  isOnline
                                    ? 'bg-emerald-500/20 text-emerald-300 border border-emerald-500/30'
                                    : 'bg-red-500/20 text-red-300 border border-red-500/30'
                                }`}>
                                  {isOnline ? 'ONLINE' : 'OFFLINE'}
                                </span>
                                <span className="text-[10px] text-white/40 font-mono">
                                  ({dev.os_type || 'linux'})
                                </span>
                              </div>
                            </td>
                            <td className="py-2.5 px-3 font-mono text-[11px] text-white/75">
                              CPU {dev.cpu_percent ?? '—'}% · RAM {dev.ram_percent ?? '—'}% · Disk {dev.disk_percent ?? '—'}%
                            </td>
                            <td className="py-2.5 px-3">
                              <div className="flex flex-wrap items-center gap-1.5">
                                {dev.lab_id && (
                                  <span className="px-2 py-0.5 rounded text-[10px] bg-blue-500/20 text-blue-300 border border-blue-500/30 font-mono">
                                    {dev.lab_id}
                                  </span>
                                )}
                                {(dev.groups || []).map((g) => (
                                  <span
                                    key={g}
                                    className="px-2 py-0.5 rounded text-[10px] bg-purple-500/20 text-purple-300 border border-purple-500/30 font-mono flex items-center gap-1"
                                  >
                                    {g}
                                    <button
                                      onClick={() => handleRemoveFromGroup(dev, g)}
                                      className="hover:text-red-400 text-white/40 ml-0.5"
                                      title={`Remove from group [${g}]`}
                                    >
                                      ✕
                                    </button>
                                  </span>
                                ))}
                                <button
                                  onClick={() => setShowAssignGroupModal(dev)}
                                  className="px-1.5 py-0.5 rounded text-[10px] bg-white/5 hover:bg-white/10 text-white/50 hover:text-white border border-white/10"
                                >
                                  + group
                                </button>
                              </div>
                            </td>
                            <td className="py-2.5 px-3 text-right">
                              <button
                                onClick={() => handleDeleteDevice(dev)}
                                className="px-2 py-1 rounded bg-red-500/10 hover:bg-red-500 text-[11px] text-red-400 hover:text-white border border-red-500/20 transition-all"
                              >
                                Delete 🗑️
                              </button>
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          </motion.div>
        </>
      ) : (
        <div className="card">
          <div className="card-body">
            <h2 className="text-sm font-semibold text-white/90 mb-3">Database Operations Log</h2>
            <pre className="p-3 rounded-lg bg-black/50 border border-white/10 text-xs font-mono text-emerald-300 max-h-[380px] overflow-auto">
              {outputLines.join('\n')}
            </pre>
          </div>
        </div>
      )}

      <AnimatePresence>
        {showAddHostModal && (
          <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/70 backdrop-blur-sm">
            <motion.div
              initial={{ opacity: 0, scale: 0.95 }}
              animate={{ opacity: 1, scale: 1 }}
              exit={{ opacity: 0, scale: 0.95 }}
              className="bg-neutral-900 border border-white/15 rounded-xl p-6 max-w-md w-full shadow-2xl flex flex-col gap-4 text-white"
            >
              <div className="flex items-center justify-between border-b border-white/10 pb-3">
                <h3 className="font-bold text-sm text-purple-400 font-mono">➕ Add Device to Supabase DB</h3>
                <button onClick={() => setShowAddHostModal(false)} className="text-white/40 hover:text-white">✕</button>
              </div>

              <form onSubmit={handleAddDevice} className="flex flex-col gap-3 text-xs">
                <div className="flex flex-col gap-1">
                  <label className="text-white/60">Hostname (must match alias used by Ansible)</label>
                  <input
                    type="text"
                    placeholder="e.g. lab1-pc01, win_test"
                    value={newHostAlias}
                    onChange={(e) => setNewHostAlias(e.target.value)}
                    required
                    className="bg-black/50 border border-white/15 rounded px-3 py-2 font-mono focus:border-purple-500 outline-none"
                  />
                </div>

                <div className="flex flex-col gap-1">
                  <label className="text-white/60">IP Address</label>
                  <input
                    type="text"
                    placeholder="e.g. 192.168.1.50"
                    value={newHostIp}
                    onChange={(e) => setNewHostIp(e.target.value)}
                    required
                    className="bg-black/50 border border-white/15 rounded px-3 py-2 font-mono focus:border-purple-500 outline-none"
                  />
                </div>

                <div className="grid grid-cols-2 gap-2">
                  <div className="flex flex-col gap-1">
                    <label className="text-white/60">OS Type</label>
                    <select
                      value={newHostOs}
                      onChange={(e) => {
                        const val = e.target.value;
                        setNewHostOs(val);
                        if (newHostGroup === 'linux_hosts' || newHostGroup === 'windows_hosts') {
                          setNewHostGroup(val === 'windows' ? 'windows_hosts' : 'linux_hosts');
                        }
                      }}
                      className="bg-black/50 border border-white/15 rounded px-3 py-2 font-mono focus:border-purple-500 outline-none text-white"
                    >
                      <option value="linux">Linux</option>
                      <option value="windows">Windows</option>
                    </select>
                  </div>

                  <div className="flex flex-col gap-1">
                    <label className="text-white/60">Lab ID</label>
                    <input
                      type="text"
                      placeholder="e.g. lab_1"
                      value={newHostLab}
                      onChange={(e) => setNewHostLab(e.target.value)}
                      className="bg-black/50 border border-white/15 rounded px-3 py-2 font-mono focus:border-purple-500 outline-none"
                    />
                  </div>
                </div>

                <div className="flex flex-col gap-1">
                  <label className="text-white/60">MAC Address (Optional)</label>
                  <input
                    type="text"
                    placeholder="e.g. 00:1A:2B:3C:4D:5E"
                    value={newHostMac}
                    onChange={(e) => setNewHostMac(e.target.value)}
                    className="bg-black/50 border border-white/15 rounded px-3 py-2 font-mono focus:border-purple-500 outline-none"
                  />
                </div>

                <div className="flex flex-col gap-1">
                  <label className="text-white/60">Groups (comma-separated)</label>
                  <input
                    type="text"
                    placeholder="e.g. linux_hosts, webservers"
                    value={newHostGroup}
                    onChange={(e) => setNewHostGroup(e.target.value)}
                    className="bg-black/50 border border-white/15 rounded px-3 py-2 font-mono focus:border-purple-500 outline-none"
                  />
                </div>

                <div className="flex justify-end gap-2 pt-3 border-t border-white/10">
                  <button
                    type="button"
                    onClick={() => setShowAddHostModal(false)}
                    className="px-4 py-1.5 rounded bg-white/10 hover:bg-white/20 text-white"
                  >
                    Cancel
                  </button>
                  <button
                    type="submit"
                    className="px-4 py-1.5 rounded bg-purple-600 hover:bg-purple-500 text-white font-semibold"
                  >
                    Save to DB
                  </button>
                </div>
              </form>
            </motion.div>
          </div>
        )}
      </AnimatePresence>

      <AnimatePresence>
        {showAssignGroupModal && (
          <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/70 backdrop-blur-sm">
            <motion.div
              initial={{ opacity: 0, scale: 0.95 }}
              animate={{ opacity: 1, scale: 1 }}
              exit={{ opacity: 0, scale: 0.95 }}
              className="bg-neutral-900 border border-white/15 rounded-xl p-5 max-w-sm w-full shadow-2xl flex flex-col gap-3 text-white"
            >
              <h3 className="font-bold text-sm text-purple-400 font-mono">
                Assign <span className="text-white">{showAssignGroupModal.hostname}</span> to Group(s)
              </h3>

              <div className="flex flex-col gap-1 text-xs">
                <label className="text-white/60">Group Name(s):</label>
                <input
                  type="text"
                  placeholder="e.g. webservers, database"
                  value={targetGroupInput}
                  onChange={(e) => setTargetGroupInput(e.target.value)}
                  className="bg-black/50 border border-white/15 rounded px-3 py-2 font-mono focus:border-purple-500 outline-none text-xs"
                />
              </div>

              <div className="flex justify-end gap-2 pt-2">
                <button
                  onClick={() => setShowAssignGroupModal(null)}
                  className="px-3 py-1.5 rounded bg-white/10 hover:bg-white/20 text-xs text-white"
                >
                  Cancel
                </button>
                <button
                  onClick={() => handleAssignToGroup(showAssignGroupModal)}
                  className="px-3 py-1.5 rounded bg-purple-600 hover:bg-purple-500 text-xs text-white font-semibold"
                >
                  Assign Group(s)
                </button>
              </div>
            </motion.div>
          </div>
        )}
      </AnimatePresence>
    </div>
  );
}