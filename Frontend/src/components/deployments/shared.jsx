// src/components/deployments/shared.jsx
import React from 'react';
import { motion } from 'framer-motion';
import { Chip } from '../ui';

/** Same overlay/panel look as TaskModal in DomainPages.jsx. */
export function Modal({ title, children, onClose, width = 'max-w-md', footer }) {
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 backdrop-blur-sm p-4" role="dialog" aria-modal="true">
      <motion.div
        initial={{ opacity: 0, scale: 0.95 }} animate={{ opacity: 1, scale: 1 }}
        className={`w-full ${width} rounded-xl p-5 border border-white/10 shadow-2xl max-h-[90vh] overflow-y-auto`}
        style={{ background: '#16171b' }}
      >
        <div className="flex items-start justify-between mb-3">
          <h3 className="text-sm font-semibold text-white">{title}</h3>
          {onClose && <button className="text-white/40 hover:text-white text-xs" onClick={onClose} aria-label="Close">✕</button>}
        </div>
        {children}
        {footer && <div className="flex justify-end gap-2 mt-4">{footer}</div>}
      </motion.div>
    </div>
  );
}

const HOST_CHIP = {
  success: ['ok', 'Success'], skipped: ['purple', 'Skipped'], failed: ['err', 'Failed'],
  unreachable: ['warn', 'Unreachable'], running: ['run', 'Running'], pending: ['warn', 'Pending'],
  cancelled: ['purple', 'Cancelled'],
};
const JOB_CHIP = {
  pending: ['warn', 'Queued'], running: ['run', 'Running'], completed: ['ok', 'Completed'],
  partial: ['warn', 'Partial'], failed: ['err', 'Failed'], cancelled: ['purple', 'Cancelled'],
};

export function StatusChip({ status, kind = 'host' }) {
  const [variant, label] = (kind === 'job' ? JOB_CHIP : HOST_CHIP)[status] || ['warn', status || '—'];
  return <Chip variant={variant}>{label}</Chip>;
}

export function Check({ checked, onChange, label, hint, disabled }) {
  return (
    <label className={`flex items-start gap-2 text-xs ${disabled ? 'opacity-40' : 'cursor-pointer'}`}>
      <input type="checkbox" className="mt-[2px] accent-[#17c97c]" checked={!!checked} disabled={disabled}
        onChange={(e) => onChange(e.target.checked)} />
      <span>
        <span className="text-white/80">{label}</span>
        {hint && <span className="block text-[10.5px] text-white/35 mt-[1px]">{hint}</span>}
      </span>
    </label>
  );
}

export function FieldError({ children }) {
  return children ? <div className="text-[10.5px] mt-1" style={{ color: '#e05555' }}>{children}</div> : null;
}

export function Notice({ tone = 'warn', children }) {
  const c = { warn: ['rgba(240,160,32,0.07)', '#f0a020'], err: ['rgba(224,85,85,0.07)', '#e05555'], info: ['rgba(77,155,255,0.07)', '#4d9bff'] }[tone];
  return (
    <div className="text-[11.5px] leading-relaxed rounded-md px-3 py-2" style={{ background: c[0], borderLeft: `2px solid ${c[1]}`, color: 'rgba(255,255,255,0.7)' }}>
      {children}
    </div>
  );
}

export const DeployIcon = ({ color = 'currentColor', size = 18 }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke={color} strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z" />
    <polyline points="3.27 6.96 12 12.01 20.73 6.96" /><line x1="12" y1="22.08" x2="12" y2="12" />
  </svg>
);

export const fmtTime = (t) => (t ? new Date(t).toLocaleString() : '—');
