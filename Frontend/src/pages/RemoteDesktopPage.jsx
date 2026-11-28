// src/pages/RemoteDesktopPage.jsx
import React, { useEffect, useState } from 'react';
import { useParams, useNavigate } from 'react-router-dom';
import { supabase } from '../api/client';

export default function RemoteDesktopPage() {
  const { hostname } = useParams();
  const navigate = useNavigate();

  const [device, setDevice] = useState(null);
  const [sessionUrl, setSessionUrl] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  useEffect(() => {
    async function initSession() {
      try {
        setLoading(true);
        // 1. Fetch device record from Supabase
        const { data, error: dbError } = await supabase
          .from('devices')
          .select('*')
          .eq('hostname', hostname)
          .single();

        if (dbError || !data) throw new Error(`Device '${hostname}' not found`);
        setDevice(data);

        // 2. Request encrypted Guacamole session URL from FastAPI backend
        const res = await fetch('http://localhost:8000/api/remote/token', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            hostname: data.ip_address || data.hostname,
            protocol: data.os_type === 'windows' ? 'rdp' : 'vnc',
            port: data.os_type === 'windows' ? 3389 : 5900,
            username: 'ansible_user',
            password: 'PASS@123'
          })
        });

        const tokenData = await res.json();
        if (!res.ok) throw new Error(tokenData.detail || 'Failed to initialize session');

        setSessionUrl(tokenData.session_url);
      } catch (err) {
        setError(err.message);
      } finally {
        setLoading(false);
      }
    }

    if (hostname) initSession();
  }, [hostname]);

  return (
    <div className="w-screen h-screen bg-slate-950 flex flex-col overflow-hidden">
      {/* Top Session Bar */}
      <div className="h-11 bg-slate-900 border-b border-slate-800 px-4 flex items-center justify-between text-slate-200">
        <div className="flex items-center gap-3">
          <button
            onClick={() => navigate(-1)}
            className="text-xs px-2.5 py-1 rounded bg-slate-800 hover:bg-slate-700 text-slate-300 transition"
          >
            ← Back to Dashboard
          </button>
          <span className="text-sm font-semibold text-white">
            Remote Control: <span className="text-cyan-400 font-mono">{hostname}</span>
          </span>
          {device && (
            <span className="text-xs font-mono text-slate-400">
              ({device.ip_address} • {device.os_type?.toUpperCase()})
            </span>
          )}
        </div>

        <div className="flex items-center gap-2">
          <span className="inline-block w-2 h-2 rounded-full bg-emerald-500 animate-pulse" />
          <span className="text-xs text-emerald-400 font-medium">Guacamole Stream Active</span>
        </div>
      </div>

      {/* Main Screen Stream Area */}
      <div className="flex-1 relative bg-black flex items-center justify-center">
        {loading && (
          <div className="text-cyan-400 text-sm font-medium flex items-center gap-2">
            <span>🔄</span> Initializing remote desktop stream for {hostname}...
          </div>
        )}

        {error && (
          <div className="p-4 bg-rose-950/40 border border-rose-800/60 rounded-lg text-rose-300 text-sm text-center max-w-md">
            <p className="font-semibold text-white mb-1">Session Error</p>
            <p className="text-xs text-rose-400 mb-3">{error}</p>
            <button
              onClick={() => navigate(-1)}
              className="px-3 py-1 bg-rose-600 text-white rounded text-xs"
            >
              Return to Dashboard
            </button>
          </div>
        )}

        {sessionUrl && !loading && !error && (
          <iframe
            src={sessionUrl}
            title={`Remote Access - ${hostname}`}
            className="w-full h-full border-none"
            allow="fullscreen; clipboard-read; clipboard-write"
          />
        )}
      </div>
    </div>
  );
}