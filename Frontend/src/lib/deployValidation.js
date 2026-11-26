// src/lib/deployValidation.js
//
// Client-side mirror of backend/utils/deploy_validation.py. This is for instant
// feedback ONLY — the database and the backend runner re-validate everything
// and are the authority. Keep the two in sync (tests/ has parity cases).

export const APP_EXT = {
  windows: ['.exe', '.msi', '.msu', '.msp'],
  linux: ['.deb', '.rpm', '.sh', '.appimage'],
};
export const PATCH_EXT = { windows: ['.msu', '.msp'], linux: ['.deb', '.rpm'] };

const ALLOWED_MIME = new Set([
  '', 'application/octet-stream', 'binary/octet-stream', 'application/x-msdownload', 'application/x-msi',
  'application/x-ms-installer', 'application/vnd.ms-cab-compressed', 'application/x-rpm',
  'application/x-redhat-package-manager', 'application/vnd.debian.binary-package',
  'application/x-debian-package', 'application/x-sh', 'application/x-shellscript', 'text/x-shellscript',
  'application/x-executable', 'application/x-elf', 'application/vnd.appimage',
  'application/x-iso9660-appimage', 'application/x-dosexec',
]);

export const ext = (name = '') => {
  const i = name.lastIndexOf('.');
  return i > 0 ? name.slice(i).toLowerCase() : '';
};

export function osFromExt(e) {
  if (APP_EXT.windows.includes(e) && !APP_EXT.linux.includes(e)) return 'windows';
  if (APP_EXT.linux.includes(e)) return 'linux';
  return null;
}

/** Returns an error string or null. */
export function checkPackageFile(type, os, file) {
  const allowed = (type === 'patch' ? PATCH_EXT : APP_EXT)[os] || [];
  const e = ext(file.name);
  if (!allowed.includes(e)) return `${file.name}: ${e || 'no extension'} is not supported for ${os} ${type}s (allowed: ${allowed.join(', ')})`;
  if (!ALLOWED_MIME.has((file.type || '').toLowerCase())) return `${file.name}: unexpected content type "${file.type}"`;
  return null;
}

export function checkFilename(name) {
  if (!name) return 'Filename is required';
  if (name.length > 255) return 'Filename too long';
  if (name === '.' || name === '..' || /[\\/]/.test(name)) return 'Filename may not contain path separators';
  // eslint-disable-next-line no-control-regex
  if (/[\x00-\x1f\x7f]/.test(name)) return 'Filename contains control characters';
  return null;
}

const WIN_RESERVED = new Set(['con', 'prn', 'aux', 'nul', ...Array.from({ length: 9 }, (_, i) => `com${i + 1}`), ...Array.from({ length: 9 }, (_, i) => `lpt${i + 1}`)]);
function winSegmentError(seg) {
  if (!seg || seg === '.' || seg === '..') return "empty, '.' or '..' segment";
  // eslint-disable-next-line no-control-regex
  if (/[<>:"|?*\x00-\x1f]/.test(seg)) return 'contains characters Windows forbids';
  if (/[ .]$/.test(seg)) return 'may not end with a space or dot';
  if (WIN_RESERVED.has(seg.split('.')[0].trim().toLowerCase())) return 'is a reserved Windows device name';
  return null;
}

const LINUX_TREES = new Set(['proc', 'sys', 'dev', 'boot', 'bin', 'sbin', 'lib', 'lib32', 'lib64', 'libx32', 'run']);
const LINUX_PREFIXES = [['usr', 'bin'], ['usr', 'sbin'], ['usr', 'lib'], ['usr', 'lib32'], ['usr', 'lib64'], ['usr', 'libx32'], ['etc', 'ssh'], ['etc', 'sudoers.d'], ['etc', 'pam.d'], ['etc', 'security'], ['root', '.ssh']];
const LINUX_EXACT = new Set(['etc', 'usr', 'var', 'home', 'root']);
const WIN_TREES = new Set(['windows', 'boot', 'system volume information', '$recycle.bin', 'recovery']);

/** @returns {{value?:string,error?:string}} normalised absolute directory */
export function checkDestDir(os, raw) {
  const p = (raw || '').trim();
  if (!p) return { error: 'Destination path is required' };
  if (p.length > 1024) return { error: 'Destination path too long' };
  // eslint-disable-next-line no-control-regex
  if (/[\x00-\x1f\x7f]/.test(p)) return { error: 'Destination contains control characters' };
  if (os === 'linux') {
    if (!p.startsWith('/')) return { error: "Linux destination must start with '/'" };
    if (p.includes('\\')) return { error: 'Linux destination may not contain backslashes' };
    const segs = p.split('/').filter((s) => s !== '' && s !== '.');
    if (segs.includes('..')) return { error: "Destination may not contain '..'" };
    if (!segs.length) return { error: 'Destination may not be the filesystem root' };
    const low = segs.map((s) => s.toLowerCase());
    if (LINUX_TREES.has(low[0])) return { error: `Deploying into /${segs[0]} is not allowed` };
    for (const pre of LINUX_PREFIXES) if (pre.every((x, i) => low[i] === x)) return { error: `Deploying into /${segs.slice(0, pre.length).join('/')} is not allowed` };
    if (low.length === 1 && LINUX_EXACT.has(low[0])) return { error: `/${segs[0]} itself is not a valid target; use a sub-directory` };
    if (low.includes('.ssh')) return { error: 'Deploying into .ssh directories is not allowed' };
    return { value: '/' + segs.join('/') };
  }
  const w = p.replace(/\//g, '\\');
  if (w.startsWith('\\\\')) return { error: 'UNC / device paths are not allowed' };
  const m = w.match(/^([A-Za-z]):\\(.*)$/);
  if (!m) return { error: 'Windows destination must look like C:\\Folder' };
  const segs = m[2].split('\\').filter(Boolean);
  if (!segs.length) return { error: 'Destination may not be a drive root' };
  for (const s of segs) { const e = winSegmentError(s); if (e) return { error: `Invalid segment "${s}": ${e}` }; }
  if (WIN_TREES.has(segs[0].toLowerCase())) return { error: `Deploying into ${m[1].toUpperCase()}:\\${segs[0]} is not allowed` };
  return { value: `${m[1].toUpperCase()}:\\${segs.join('\\')}` };
}

export function checkRelativePath(os, rel) {
  if (!rel || rel.length > 1024) return 'empty or too long path';
  // eslint-disable-next-line no-control-regex
  if (/[\x00-\x1f\x7f]/.test(rel)) return 'control characters in path';
  if (/^[/\\]/.test(rel) || /^[A-Za-z]:/.test(rel)) return 'absolute path';
  if (rel.includes('\\')) return 'backslash in path';
  for (const s of rel.split('/')) {
    if (s === '' || s === '.' || s === '..') return 'invalid path segment';
    if (s.length > 255) return 'segment too long';
    if (os === 'windows') { const e = winSegmentError(s); if (e) return `"${s}" ${e}`; }
    else if (['.ssh', 'authorized_keys', 'authorized_keys2'].includes(s.toLowerCase())) return 'SSH key material is not allowed';
  }
  return null;
}

const BAD_ARG = /[&|;<>`$^\n\r\0]/;
export function checkInstallArgs(a) {
  if (!a) return null;
  if (a.length > 500) return 'Arguments too long (max 500)';
  const m = a.match(BAD_ARG);
  return m ? `Arguments may not contain "${m[0].replace('\n', '\\n')}"` : null;
}

const PKG = /^[A-Za-z0-9][A-Za-z0-9+._:~=-]{0,127}$/;
export function parsePackages(text) {
  const items = (text || '').split(/[\s,]+/).filter(Boolean);
  const bad = items.find((p) => !PKG.test(p));
  return { items, error: bad ? `Invalid package / KB identifier: ${bad}` : items.length > 100 ? 'Too many packages (max 100)' : null };
}

export const fmtBytes = (n) => {
  if (n == null) return '—';
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0; let v = n;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i += 1; }
  return `${v.toFixed(v >= 100 || i === 0 ? 0 : 1)} ${u[i]}`;
};
