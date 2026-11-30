// src/components/layout/Sidebar.jsx

import React, { useEffect, useState } from 'react';
import { NavLink, useLocation } from 'react-router-dom';
import { motion, AnimatePresence } from 'framer-motion';
import { supabase } from '../../api/client';

const NAV = [
  {
    section: 'Overview',
    items: [
      {
        to: '/inventory',
        label: 'Inventory',
        icon: ServerIcon,
        badgeKey: 'devices',
        bc: 'g',
      },
    ],
  },
  {
    section: 'Manage',
    expandable: true,
    key: 'manage',
    icon: WrenchIcon,
    label: 'Manage',
    children: [
      { to: '/users', label: 'Users & Access' },
      { to: '/deployments', label: 'Deployments' },
      { to: '/provision', label: 'Provisioning' },
    ],
  },
  {
    section: 'Monitor',
    expandable: true,
    key: 'monitor',
    icon: ChartIcon,
    label: 'Monitor',
    children: [
      { to: '/monitor', label: 'Monitoring' },
    ],
  },
];

const STANDALONE = [
  {
    to: '/remote-access',
    label: 'Remote Access',
    icon: MonitorIcon,
  },
  {
    to: '/backups',
    label: 'Versioned Backups',
    icon: HistoryIcon,
    roles: ['hod', 'lab_incharge'],
  },
  {
    to: '/backup',
    label: 'Backup & Recovery',
    icon: BackupIcon,
    badgeKey: 'backup',
    bc: 'g',
  },
];

const badgeCls = {
  g: 'bg-accent/10 text-accent',
  r: 'bg-red/10 text-red',
  a: 'bg-amber/10 text-amber',
};

export default function Sidebar() {
  const location = useLocation();

  const [open, setOpen] = useState({
    manage: true,
    monitor: true,
  });

  const [stats, setStats] = useState({
    devices: null,
    backup: null,
  });

  const [profile, setProfile] = useState({
    name: 'Loading...',
    role: '',
    initials: '...',
  });

  useEffect(() => {
    loadSidebarData();
  }, []);

  async function loadSidebarData() {
    try {
      const {
        data: { user },
      } = await supabase.auth.getUser();

      if (!user) {
        setProfile({
          name: 'Not signed in',
          role: '',
          initials: '?',
        });
        return;
      }

      const { data: profileData } = await supabase
        .from('profiles')
        .select('id, email, role, assigned_lab')
        .eq('id', user.id)
        .maybeSingle();

      const resolvedEmail = profileData?.email || user.email || '';
      const name =
        user.user_metadata?.full_name ||
        user.user_metadata?.name ||
        (resolvedEmail ? resolvedEmail.split('@')[0] : 'User');

      const role =
        profileData?.role ||
        user.user_metadata?.role ||
        'User';

      setProfile({
        name,
        role: formatRole(role),
        initials: getInitials(name),
      });

      const { count: deviceCount } = await supabase
        .from('devices')
        .select('*', {
          count: 'exact',
          head: true,
        });

      const { count: backupCount } = await supabase
        .from('jobs')
        .select('*', {
          count: 'exact',
          head: true,
        })
        .eq('domain', 'backup')
        .in('status', ['pending', 'running']);

      setStats({
        devices: deviceCount ?? 0,
        backup: backupCount ?? 0,
      });
    } catch (error) {
      console.error('[Sidebar] Failed to load sidebar data:', error);
    }
  }

  const toggle = (key) =>
    setOpen((previous) => ({
      ...previous,
      [key]: !previous[key],
    }));

  const isChildActive = (children) =>
    children.some((child) => location.pathname === child.to);

  return (
    <div
      className="flex flex-col flex-shrink-0 border-r"
      style={{
        width: 218,
        background: '#0f1010',
        borderColor: 'rgba(255,255,255,0.055)',
      }}
    >
      <div
        className="flex items-center gap-[10px] px-[16px] py-[18px]"
        style={{
          borderBottom: '1px solid rgba(255,255,255,0.055)',
        }}
      >
        <motion.div
          className="flex items-center justify-center rounded-[8px] font-extrabold flex-shrink-0"
          style={{
            width: 30,
            height: 30,
            background: '#17c97c',
            fontSize: 12,
            color: '#051a0e',
            letterSpacing: '-0.05em',
          }}
          whileHover={{ scale: 1.08 }}
          transition={{
            type: 'spring',
            stiffness: 420,
            damping: 22,
          }}
        >
          S
        </motion.div>

        <div>
          <div
            className="font-bold tracking-[-0.02em]"
            style={{ fontSize: 13 }}
          >
            Syntrix
          </div>

          <div
            style={{
              fontSize: 10,
              color: 'rgba(255,255,255,0.28)',
            }}
          >
            SysAdmin Platform
          </div>
        </div>
      </div>

      <div
        className="flex-1 overflow-y-auto py-[8px] px-[10px]"
        style={{ scrollbarWidth: 'none' }}
      >
        <NavLink to="/" style={{ textDecoration: 'none' }}>
          {({ isActive }) => (
            <motion.div
              className="nav-home mb-[14px]"
              style={{
                background: isActive
                  ? 'rgba(23,201,124,0.12)'
                  : 'rgba(255,255,255,0.03)',
                borderColor: isActive
                  ? 'rgba(23,201,124,0.18)'
                  : 'rgba(255,255,255,0.055)',
              }}
              whileHover={{
                background: isActive
                  ? 'rgba(23,201,124,0.16)'
                  : 'rgba(255,255,255,0.06)',
              }}
            >
              <HomeIcon
                color={
                  isActive
                    ? '#17c97c'
                    : 'rgba(255,255,255,0.45)'
                }
              />

              <span
                style={{
                  fontSize: 12.5,
                  fontWeight: 600,
                  color: isActive
                    ? '#17c97c'
                    : 'rgba(255,255,255,0.65)',
                }}
              >
                Dashboard
              </span>
            </motion.div>
          )}
        </NavLink>

        <div className="sec-label">Overview</div>

        {NAV[0].items.map((item) => (
          <StandaloneItem
            key={item.to}
            item={item}
            location={location}
            stats={stats}
          />
        ))}

        {NAV.slice(1).map((group) => (
          <div key={group.key}>
            <div className="sec-label mt-[10px]">{group.section}</div>

            <motion.div
              className="nav-parent"
              onClick={() => toggle(group.key)}
              style={{
                color:
                  open[group.key] || isChildActive(group.children)
                    ? 'rgba(255,255,255,0.82)'
                    : undefined,
              }}
              whileHover={{ paddingLeft: 13 }}
              transition={{ duration: 0.14 }}
            >
              <div className="flex items-center gap-[8px]">
                <group.icon color="currentColor" />
                <span>{group.label}</span>
              </div>

              <motion.span
                style={{
                  fontSize: 10,
                  color: 'rgba(255,255,255,0.22)',
                }}
                animate={{
                  rotate: open[group.key] ? 180 : 0,
                }}
                transition={{ duration: 0.2 }}
              >
                ▾
              </motion.span>
            </motion.div>

            <AnimatePresence>
              {open[group.key] && (
                <motion.div
                  className="nav-children"
                  initial={{ opacity: 0, height: 0 }}
                  animate={{ opacity: 1, height: 'auto' }}
                  exit={{ opacity: 0, height: 0 }}
                  transition={{ duration: 0.18 }}
                >
                  {group.children.map((child) => (
                    <NavLink
                      key={child.to}
                      to={child.to}
                      style={{ textDecoration: 'none' }}
                    >
                      {({ isActive }) => (
                        <div className={`nav-child ${isActive ? 'active' : ''}`}>
                          <span className="flex-1">{child.label}</span>
                        </div>
                      )}
                    </NavLink>
                  ))}
                </motion.div>
              )}
            </AnimatePresence>
          </div>
        ))}

        <div className="sec-label mt-[10px]">Quick access</div>

        {STANDALONE.map((item) => (
          <StandaloneItem
            key={item.to}
            item={item}
            location={location}
            stats={stats}
          />
        ))}
      </div>

      <div
        className="px-[10px] pb-[12px] pt-[10px]"
        style={{
          borderTop: '1px solid rgba(255,255,255,0.05)',
        }}
      >
        <motion.div
          className="flex items-center gap-[8px] px-[8px] py-[8px] rounded-[7px]"
          whileHover={{
            background: 'rgba(255,255,255,0.04)',
          }}
        >
          <div
            className="flex items-center justify-center rounded-full flex-shrink-0 font-bold"
            style={{
              width: 27,
              height: 27,
              background: 'rgba(77,155,255,0.14)',
              border: '1px solid rgba(77,155,255,0.22)',
              fontSize: 9.5,
              color: '#4d9bff',
            }}
          >
            {profile.initials}
          </div>

          <div className="flex-1 min-w-0">
            <div
              style={{
                fontSize: 12,
                fontWeight: 500,
                color: '#efefed',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
              }}
            >
              {profile.name}
            </div>

            <div
              style={{
                fontSize: 10,
                color: 'rgba(255,255,255,0.28)',
              }}
            >
              {profile.role}
            </div>
          </div>
        </motion.div>
      </div>
    </div>
  );
}

function StandaloneItem({ item, location, stats }) {
  const active = location.pathname === item.to;
  const badgeValue = item.badgeKey ? getBadgeValue(item.badgeKey, stats) : null;

  return (
    <NavLink to={item.to} style={{ textDecoration: 'none' }}>
      <motion.div
        className="nav-parent"
        style={{
          color: active ? '#efefed' : undefined,
          background: active ? 'rgba(255,255,255,0.05)' : undefined,
        }}
        whileHover={{ paddingLeft: 13 }}
        transition={{ duration: 0.13 }}
      >
        <div className="flex items-center gap-[8px]">
          {item.icon && (
            <item.icon color={active ? '#efefed' : 'currentColor'} />
          )}

          <span style={{ fontWeight: active ? 500 : 400 }}>
            {item.label}
          </span>
        </div>

        {badgeValue !== null && (
          <span
            className={`text-[9px] font-bold px-[5.5px] py-[1.5px] rounded-full ${
              badgeCls[item.bc]
            }`}
          >
            {badgeValue}
          </span>
        )}
      </motion.div>
    </NavLink>
  );
}

function getBadgeValue(key, stats) {
  if (stats[key] === null) return null;
  return stats[key];
}

function getInitials(name) {
  if (!name) return '?';

  const parts = name
    .trim()
    .split(/\s+/)
    .filter(Boolean);

  if (parts.length === 1) {
    return parts[0].slice(0, 2).toUpperCase();
  }

  return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
}

function formatRole(role) {
  if (!role) return 'User';

  return role
    .replace(/[_-]/g, ' ')
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

const ic = (color) => ({
  width: 14,
  height: 14,
  stroke: color || 'currentColor',
  strokeWidth: 2,
  fill: 'none',
});

function HomeIcon({ color }) {
  return (
    <svg {...ic(color)} viewBox="0 0 24 24">
      <path d="M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" />
      <polyline points="9 22 9 12 15 12 15 22" />
    </svg>
  );
}

function ServerIcon({ color }) {
  return (
    <svg {...ic(color)} viewBox="0 0 24 24">
      <rect x="2" y="3" width="20" height="14" rx="2" />
      <path d="M8 21h8M12 17v4" />
    </svg>
  );
}

function WrenchIcon({ color }) {
  return (
    <svg {...ic(color)} viewBox="0 0 24 24">
      <path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z" />
    </svg>
  );
}

function ChartIcon({ color }) {
  return (
    <svg {...ic(color)} viewBox="0 0 24 24">
      <path d="M3 3v18h18" />
      <path d="M7 16l4-4 4 4 4-4" />
    </svg>
  );
}

function MonitorIcon({ color }) {
  return (
    <svg {...ic(color)} viewBox="0 0 24 24">
      <rect x="2" y="3" width="20" height="14" rx="2" />
      <path d="M8 21h8M12 17v4" />
    </svg>
  );
}

function HistoryIcon({ color }) {
  return (
    <svg {...ic(color)} viewBox="0 0 24 24">
      <path d="M3 12a9 9 0 1 0 3-6.7L3 8" />
      <polyline points="3 3 3 8 8 8" />
      <polyline points="12 7 12 12 15 14" />
    </svg>
  );
}

function BackupIcon({ color }) {
  return (
    <svg {...ic(color)} viewBox="0 0 24 24">
      <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
      <polyline points="17 8 12 3 7 8" />
      <line x1="12" y1="3" x2="12" y2="15" />
    </svg>
  );
}