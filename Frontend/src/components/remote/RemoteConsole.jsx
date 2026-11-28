// src/components/remote/RemoteConsole.jsx
//
// Full-screen interactive remote desktop. guacamole-common-js draws the remote
// display into a <canvas> stack; mouse + keyboard are captured from that
// element and sent back through the FastAPI WebSocket tunnel.
import React, { useCallback, useEffect, useRef, useState } from 'react';
import Guacamole from 'guacamole-common-js';
import { accessToken, tunnelUrl } from '../../api/remoteAccess';

const { State } = Guacamole.Client;

const KEYSYM = { CTRL: 0xffe3, ALT: 0xffe9, DEL: 0xffff, TAB: 0xff09, SUPER: 0xffeb };

// Guacamole status codes (0x0200 = 512 ...). guacd sends these for upstream problems;
// our backend sends 769/771/516 itself (auth / lab scope / unknown device).
const STATUS_TEXT = {
  512: 'The remote desktop gateway reported an internal error.',
  513: 'The remote desktop gateway is busy. Try again in a moment.',
  514: 'The PC did not answer in time. Is it powered on and on the network?',
  515: 'The PC\'s VNC server reported an error.',
  516: 'Device not found.',
  519: 'Could not connect to the PC\'s VNC server. Check that the PC is on, then run "Prepare Host (Install VNC)". A stale or wrong VNC password shows up here too.',
  520: 'The remote desktop gateway (guacd) is not reachable. Is the guacd container running?',
  521: 'Someone else is using this session.',
  769: 'Your session expired. Reload the page and sign in again.',
  771: 'You do not have access to this device.',
};

function describeError(status) {
  const code = status?.code;
  const base = STATUS_TEXT[code];
  const msg = status?.message && !/^\d+$/.test(status.message) ? status.message : '';
  return [base, msg && msg !== base ? msg : ''].filter(Boolean).join(' — ') || `Connection error (${code ?? '?'})`;
}

const STATE_LABEL = {
  [State.IDLE]: 'Idle',
  [State.CONNECTING]: 'Connecting…',
  [State.WAITING]: 'Connecting…',
  [State.CONNECTED]: 'Connected',
  [State.DISCONNECTING]: 'Disconnecting…',
  [State.DISCONNECTED]: 'Disconnected',
};

export default function RemoteConsole({ device, onClose }) {
  const rootRef = useRef(null);      // fullscreen target
  const viewportRef = useRef(null);  // focusable; display + keyboard live here
  const clientRef = useRef(null);
  const [state, setState] = useState(State.CONNECTING);
  const [error, setError] = useState('');
  const [isFs, setIsFs] = useState(false);
  const [clipOpen, setClipOpen] = useState(false);
  const [clipText, setClipText] = useState('');
  const [remoteClip, setRemoteClip] = useState('');

  // ------------------------------------------------------------ connect
  useEffect(() => {
    let disposed = false;
    let client = null;
    let keyboard = null;
    let resizeObs = null;
    let resizeTimer = null;
    let isUp = false;
    const viewport = viewportRef.current;

    (async () => {
      let token;
      try { token = await accessToken(); } catch (e) { setError(e.message); setState(State.DISCONNECTED); return; }
      if (disposed) return;

      const rect = viewport.getBoundingClientRect();
      const width = Math.max(640, Math.floor(rect.width));
      const height = Math.max(480, Math.floor(rect.height));

      const tunnel = new Guacamole.WebSocketTunnel(tunnelUrl(device.id));
      client = new Guacamole.Client(tunnel);
      clientRef.current = client;
      const display = client.getDisplay();
      const el = display.getElement();
      el.style.cursor = 'none';             // the remote cursor is drawn in the canvas
      viewport.appendChild(el);

      client.onstatechange = (s) => { isUp = s === State.CONNECTED; if (!disposed) setState(s); };
      const fail = (status) => { if (!disposed) setError(describeError(status)); };
      client.onerror = fail;
      tunnel.onerror = fail;

      // Remote -> local clipboard
      client.onclipboard = (stream, mimetype) => {
        if (!/^text\//.test(mimetype)) return;
        const reader = new Guacamole.StringReader(stream);
        let data = '';
        reader.ontext = (t) => { data += t; };
        reader.onend = () => !disposed && setRemoteClip(data);
      };

      // Fit the remote desktop inside the viewport. A VNC desktop has a fixed
      // resolution, so scale to fit in both directions (e.g. fullscreen).
      const fit = () => {
        const dw = display.getWidth();
        const dh = display.getHeight();
        if (!dw || !dh) return;
        const r = viewport.getBoundingClientRect();
        display.scale(Math.min(r.width / dw, r.height / dh));
      };
      display.onresize = fit;

      resizeObs = new ResizeObserver(() => {
        fit();
        clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => {
          const r = viewport.getBoundingClientRect();
          if (isUp && r.width > 200 && r.height > 200) {
            client.sendSize(Math.floor(r.width), Math.floor(r.height));   // best effort: only some VNC servers (TigerVNC) can resize
          }
        }, 500);
      });
      resizeObs.observe(viewport);

      // Mouse: clicks, drag, wheel. `true` = translate for the display scale.
      const mouse = new Guacamole.Mouse(el);
      mouse.onEach(['mousedown', 'mouseup', 'mousemove'], (e) => {
        if (e.type === 'mousedown') viewport.focus();
        client.sendMouseState(e.state, true);
      });

      // Keyboard is bound to the focusable viewport, NOT document: keys are
      // captured only while the console has focus, nothing leaks to the rest of
      // the app, and the listeners die with the element on unmount.
      keyboard = new Guacamole.Keyboard(viewport);
      keyboard.onkeydown = (keysym) => { client.sendKeyEvent(1, keysym); return false; };
      keyboard.onkeyup = (keysym) => { client.sendKeyEvent(0, keysym); };
      viewport.focus();
      viewport.addEventListener('blur', () => keyboard && keyboard.reset());   // release stuck modifiers

      client.connect(new URLSearchParams({ token, width, height, dpi: 96 }).toString());
    })();

    return () => {
      disposed = true;
      clearTimeout(resizeTimer);
      resizeObs?.disconnect();
      if (keyboard) { keyboard.onkeydown = null; keyboard.onkeyup = null; keyboard.reset(); }
      try { client?.disconnect(); } catch { /* already closed */ }
      clientRef.current = null;
      if (viewport) viewport.replaceChildren();
      if (document.fullscreenElement) document.exitFullscreen?.().catch(() => {});
    };
  }, [device.id]);

  // ------------------------------------------------------------ fullscreen
  useEffect(() => {
    const onFs = () => {
      const on = document.fullscreenElement === rootRef.current;
      setIsFs(on);
      // Best effort (Chromium): let the remote PC receive Esc / Win / Alt+Tab.
      if (on) navigator.keyboard?.lock?.(['Escape', 'Tab', 'MetaLeft', 'MetaRight', 'AltLeft', 'AltRight']).catch(() => {});
      else navigator.keyboard?.unlock?.();
      viewportRef.current?.focus();
    };
    document.addEventListener('fullscreenchange', onFs);
    return () => document.removeEventListener('fullscreenchange', onFs);
  }, []);

  const toggleFullscreen = () => {
    if (document.fullscreenElement) document.exitFullscreen();
    else rootRef.current?.requestFullscreen?.().catch(() => {});
  };

  // ------------------------------------------------------------ toolbar actions
  const sendCombo = useCallback((keys) => {
    const c = clientRef.current;
    if (!c) return;
    keys.forEach((k) => c.sendKeyEvent(1, k));
    [...keys].reverse().forEach((k) => c.sendKeyEvent(0, k));
    viewportRef.current?.focus();
  }, []);

  const pasteToRemote = () => {
    const c = clientRef.current;
    if (!c || !clipText) return;
    const stream = c.createClipboardStream('text/plain');
    const writer = new Guacamole.StringWriter(stream);
    writer.sendText(clipText);
    writer.sendEnd();
    viewportRef.current?.focus();
  };

  const disconnect = () => {
    try { clientRef.current?.disconnect(); } catch { /* ignore */ }
    onClose();
  };

  const connected = state === State.CONNECTED;
  const dead = state === State.DISCONNECTED;
  const pill = error
    ? { bg: 'rgba(224,85,85,0.12)', fg: '#e05555', text: 'Disconnected' }
    : connected ? { bg: 'rgba(23,201,124,0.12)', fg: '#17c97c', text: 'Connected' }
      : dead ? { bg: 'rgba(240,160,32,0.12)', fg: '#f0a020', text: 'Disconnected' }
        : { bg: 'rgba(77,155,255,0.12)', fg: '#4d9bff', text: STATE_LABEL[state] || 'Connecting…' };

  return (
    <div ref={rootRef} className="fixed inset-0 z-50 flex flex-col" style={{ background: '#08080a' }}>
      {/* toolbar */}
      <div className="flex items-center gap-2 px-3 py-2 border-b flex-wrap" style={{ background: '#101012', borderColor: 'rgba(255,255,255,0.07)' }}>
        <div className="text-[12.5px] font-semibold text-white mr-1">{device.hostname}</div>
        <span className="text-[10.5px] text-white/35 mr-2">{device.ip_address}</span>
        <span className="text-[10.5px] font-bold px-2 py-[2px] rounded-full" style={{ background: pill.bg, color: pill.fg }}>{pill.text}</span>
        <div className="flex-1" />
        <button className="btn-ghost" disabled={!connected} onClick={() => sendCombo([KEYSYM.CTRL, KEYSYM.ALT, KEYSYM.DEL])}>Ctrl+Alt+Del</button>
        <button className="btn-ghost" disabled={!connected} onClick={() => sendCombo([KEYSYM.ALT, KEYSYM.TAB])}>Alt+Tab</button>
        <button className="btn-ghost" disabled={!connected} onClick={() => sendCombo([KEYSYM.SUPER])}>Win</button>
        <div className="relative">
          <button className="btn-ghost" onClick={() => setClipOpen((o) => !o)}>Clipboard</button>
          {clipOpen && (
            <div className="absolute right-0 mt-2 w-[320px] rounded-lg p-3 z-10 border border-white/10 shadow-2xl" style={{ background: '#16171b' }}>
              <div className="text-[10.5px] text-white/40 mb-1">Send text to the remote PC</div>
              <textarea className="inp w-full" rows={3} value={clipText} onChange={(e) => setClipText(e.target.value)} placeholder="Paste text here…" />
              <button className="btn-accent mt-2" disabled={!connected || !clipText} onClick={pasteToRemote}>Send to remote clipboard</button>
              <div className="text-[10.5px] text-white/40 mt-3 mb-1">Last text copied on the remote PC</div>
              <textarea className="inp w-full" rows={3} readOnly value={remoteClip} placeholder="Nothing copied yet" />
              <button className="btn-ghost mt-2" disabled={!remoteClip} onClick={() => navigator.clipboard?.writeText(remoteClip)}>Copy to my clipboard</button>
            </div>
          )}
        </div>
        <button className="btn-ghost" onClick={toggleFullscreen}>{isFs ? 'Exit fullscreen' : 'Fullscreen'}</button>
        <button className="btn-accent" style={{ background: '#e05555', color: '#fff' }} onClick={disconnect}>Disconnect</button>
      </div>

      {/* viewport */}
      <div className="relative flex-1 min-h-0">
        <div
          ref={viewportRef}
          tabIndex={0}
          className="absolute inset-0 flex items-center justify-center overflow-hidden outline-none"
          aria-label={`Remote desktop of ${device.hostname}`}
        />
        {(error || dead) && (
          <div className="absolute inset-0 flex items-center justify-center bg-black/70">
            <div className="max-w-md text-center p-6 rounded-xl border border-white/10" style={{ background: '#16171b' }}>
              <div className="text-sm font-semibold text-white mb-2">{error ? 'Connection failed' : 'Session ended'}</div>
              <div className="text-[12px] text-white/60 mb-4">{error || 'The remote session was closed.'}</div>
              <button className="btn-accent" onClick={onClose}>Back to devices</button>
            </div>
          </div>
        )}
        {!connected && !error && !dead && (
          <div className="absolute inset-0 flex items-center justify-center pointer-events-none text-[12px] text-white/50">Connecting to {device.hostname}…</div>
        )}
      </div>
    </div>
  );
}
