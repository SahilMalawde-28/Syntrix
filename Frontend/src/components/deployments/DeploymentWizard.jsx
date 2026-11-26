// src/components/deployments/DeploymentWizard.jsx
//
// Steps: 1 Type -> 2 Artifact/Package -> 3 Configure -> 4 Targets -> 5 Review -> 6 Confirm (modal)
// Step 7 (live execution + logs) is the Monitor tab, opened automatically after creation.
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Card, CardHeader, Input, Select, Spinner, ProgressBar } from '../ui';
import DeviceMatrix from './DeviceMatrix';
import { Check, FieldError, Modal, Notice } from './shared';
import {
  uploadFileArtifact, uploadFolderArtifact, createDeployment, MAX_UPLOAD_MB, MAX_FOLDER_FILES,
} from '../../api/deployments';
import {
  APP_EXT, PATCH_EXT, ext, osFromExt, checkPackageFile, checkFilename, checkDestDir,
  checkInstallArgs, parsePackages, fmtBytes,
} from '../../lib/deployValidation';

const TYPES = [
  { id: 'application', title: 'Application', sub: 'Install software from an uploaded installer', hint: '.exe .msi .msu .msp · .deb .rpm .sh .AppImage' },
  { id: 'patch', title: 'Patch', sub: 'Windows updates · Linux package updates', hint: 'Controlled — never an unapproved system-wide update' },
  { id: 'file', title: 'File', sub: 'Copy one file to a destination path', hint: 'Optional overwrite · explicit permissions' },
  { id: 'folder', title: 'Folder', sub: 'Copy a whole folder, structure preserved', hint: 'Recursive · merge / overwrite options' },
];
const STEPS = ['Type', 'Artifact', 'Configure', 'Targets', 'Review', 'Confirm'];

const ARG_PRESETS = {
  windows: { '.msi': ['/qn /norestart'], '.msp': ['/qn /norestart'], '.msu': ['/quiet /norestart'],
    '.exe': ['/S', '/silent /norestart', '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART', '/quiet /norestart'] },
  linux: { '.sh': ['-y'], '.deb': [], '.rpm': [], '.appimage': [] },
};

const label = { display: 'block', fontSize: 10.5, fontWeight: 500, color: 'rgba(255,255,255,0.38)', marginBottom: 5 };

export default function DeploymentWizard({ profile, devices, onCreated }) {
  const isHod = profile.role === 'hod';
  const [step, setStep] = useState(1);
  const [type, setType] = useState(null);
  const [os, setOs] = useState('linux');
  const [patchMode, setPatchMode] = useState('package_file');

  // step 2
  const [pick, setPick] = useState(null);              // File | FileList
  const [name, setName] = useState('');
  const [desc, setDesc] = useState('');
  const [packagesText, setPackagesText] = useState('');
  const [artifact, setArtifact] = useState(null);
  const [upload, setUpload] = useState(null);
  const [uploading, setUploading] = useState(false);
  const [err, setErr] = useState('');
  const abortRef = useRef(null);

  // step 3
  const [args, setArgs] = useState('');
  const [verifyName, setVerifyName] = useState('');
  const [reboot, setReboot] = useState(false);
  const [allowScript, setAllowScript] = useState(false);
  const [fullApproved, setFullApproved] = useState(false);
  const [destPath, setDestPath] = useState('');
  const [destName, setDestName] = useState('');
  const [overwrite, setOverwrite] = useState(false);
  const [merge, setMerge] = useState(true);
  const [fileMode, setFileMode] = useState('');

  // step 4
  const [selected, setSelected] = useState([]);
  const [labScope, setLabScope] = useState('all');

  // step 6
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [ack, setAck] = useState(false);
  const [typed, setTyped] = useState('');
  const [submitting, setSubmitting] = useState(false);

  const labs = useMemo(() => [...new Set(devices.map((d) => d.lab_id).filter(Boolean))].sort(), [devices]);
  const needsUpload = type === 'application' || type === 'file' || type === 'folder' || (type === 'patch' && patchMode === 'package_file');
  const needsDest = type === 'file' || type === 'folder';
  const fileExt = pick && !(pick instanceof FileList) ? ext(pick.name) : '';
  const parsedPkgs = parsePackages(packagesText);

  // changing anything that the uploaded artifact was registered with invalidates it
  useEffect(() => { setArtifact(null); setUpload(null); }, [pick, os, type, patchMode]);

  function choosePackageFile(f) {
    setErr(''); setPick(f || null);
    if (f && (type === 'application' || type === 'patch')) {
      const guess = osFromExt(ext(f.name));
      if (guess) setOs(guess);
      if (!name) setName(f.name.replace(/\.[^.]+$/, ''));
    }
    if (f && !name && type !== 'application' && type !== 'patch') setName(f.name);
  }

  function chooseFolder(list) {
    setErr(''); setPick(list && list.length ? list : null);
    if (list?.length && !name) setName((list[0].webkitRelativePath || '').split('/')[0]);
  }

  async function doUpload() {
    setErr(''); setUploading(true); abortRef.current = new AbortController();
    try {
      let res;
      if (type === 'folder') {
        res = await uploadFolderArtifact({ files: pick, os, name, description: desc, profile, labId: labScope === 'all' ? null : labScope,
          onProgress: setUpload, signal: abortRef.current.signal });
      } else {
        const bad = (type === 'application' || type === 'patch') ? checkPackageFile(type, os, pick) : checkFilename(pick.name);
        if (bad) throw new Error(bad);
        res = await uploadFileArtifact({ file: pick, type, os, name, description: desc, profile, labId: labScope === 'all' ? null : labScope,
          onProgress: setUpload, signal: abortRef.current.signal });
      }
      setArtifact(res);
    } catch (e) { setErr(e.message); } finally { setUploading(false); }
  }

  // ----------------------------------------------------------------- validation per step
  const destCheck = needsDest ? checkDestDir(os, destPath) : { value: null };
  const nameErr = type === 'file' && destName ? checkFilename(destName) : null;
  const argsErr = checkInstallArgs(args);

  function stepProblem(s) {
    if (s === 1 && !type) return 'Choose a deployment type';
    if (s === 2) {
      if (needsUpload && !artifact) return 'Upload the artifact to continue';
      if (type === 'patch' && patchMode === 'update_packages' && (parsedPkgs.error || !parsedPkgs.items.length)) return parsedPkgs.error || 'Enter at least one package or KB id';
    }
    if (s === 3) {
      if (needsDest && destCheck.error) return destCheck.error;
      if (nameErr) return nameErr;
      if (argsErr) return argsErr;
      if (type === 'application' && os === 'windows' && fileExt === '.exe' && !args.trim()) return '.exe installers need explicit silent-install arguments';
      if ((type === 'application') && fileExt === '.sh' && !allowScript) return 'Authorise script execution to deploy a .sh installer';
      if (type === 'patch' && patchMode === 'update_all' && !fullApproved) return 'Approve the system-wide update to continue';
      if (fileMode && !/^[0-7]{3,4}$/.test(fileMode)) return 'File mode must be octal, e.g. 0644';
    }
    if (s === 4 && !selected.length) return 'Select at least one computer';
    return null;
  }
  const problem = stepProblem(step);
  const next = () => { if (!problem) setStep((s) => Math.min(5, s + 1)); };

  // ----------------------------------------------------------------- submit
  const selectedDevices = devices.filter((d) => selected.includes(d.hostname));
  const offlineCount = selectedDevices.filter((d) => !d.is_online).length;
  const artifactLabel = artifact ? `${artifact.name} · ${fmtBytes(artifact.size)}${artifact.fileCount ? ` · ${artifact.fileCount} files` : ''}` : '—';
  const needsTyped = type === 'patch' && patchMode === 'update_all';

  async function submit() {
    setSubmitting(true); setErr('');
    try {
      const res = await createDeployment({
        deployment_type: type, target_os: os,
        target_lab: isHod ? labScope : profile.assigned_lab,
        artifact_id: artifact?.id || null,
        destination_path: needsDest ? destCheck.value : null,
        dest_filename: type === 'file' ? (destName || artifact?.filename) : null,
        installation_arguments: args.trim() || null,
        verify_name: verifyName.trim() || null,
        overwrite_existing: overwrite, merge_existing: merge,
        file_mode: os === 'linux' && fileMode ? fileMode : null,
        reboot_after: reboot, allow_script_execution: allowScript,
        patch_mode: type === 'patch' ? patchMode : null,
        packages: type === 'patch' && patchMode === 'update_packages' ? parsedPkgs.items : [],
        full_update_approved: type === 'patch' && patchMode === 'update_all' && fullApproved,
        target_devices: selected,
      });
      setConfirmOpen(false);
      onCreated(res.job_id);
    } catch (e) { setErr(e.message); setConfirmOpen(false); } finally { setSubmitting(false); }
  }

  // ----------------------------------------------------------------- render
  const pct = upload?.total ? Math.round((upload.loaded / upload.total) * 100) : 0;

  return (
    <div className="flex flex-col gap-[14px]">
      {/* stepper */}
      <div className="flex items-center gap-2 flex-wrap" aria-label="Progress">
        {STEPS.map((s, i) => {
          const n = i + 1; const active = Math.min(step, 6) === n; const done = n < step;
          return (
            <div key={s} className="flex items-center gap-2">
              <div className="flex items-center justify-center rounded-full text-[10px] font-bold"
                style={{ width: 20, height: 20, background: done ? '#17c97c' : active ? 'rgba(23,201,124,0.15)' : 'rgba(255,255,255,0.06)',
                  color: done ? '#051a0e' : active ? '#17c97c' : 'rgba(255,255,255,0.35)', border: active ? '1px solid #17c97c' : '1px solid transparent' }}>{done ? '✓' : n}</div>
              <span className="text-[11.5px]" style={{ color: active ? '#efefed' : 'rgba(255,255,255,0.35)' }}>{s}</span>
              {n < STEPS.length && <span className="text-white/15">—</span>}
            </div>
          );
        })}
      </div>

      <Card hover={false}>
        <div className="card-body" style={{ padding: '18px 22px' }}>
          {/* ---------------------------------------------------------- 1 */}
          {step === 1 && (
            <>
              <CardHeader title="1 · What do you want to deploy?" />
              <div className="grid gap-3" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(210px, 1fr))' }}>
                {TYPES.map((t) => (
                  <button key={t.id} onClick={() => { setType(t.id); setPick(null); setName(''); setErr(''); }}
                    className="text-left rounded-lg p-4 transition-colors" aria-pressed={type === t.id}
                    style={{ background: type === t.id ? 'rgba(23,201,124,0.08)' : 'rgba(255,255,255,0.03)',
                      border: `1px solid ${type === t.id ? 'rgba(23,201,124,0.5)' : 'rgba(255,255,255,0.07)'}` }}>
                    <div className="text-[13px] font-semibold text-white mb-1">{t.title}</div>
                    <div className="text-[11.5px] text-white/50 mb-2">{t.sub}</div>
                    <div className="text-[10.5px] text-white/30">{t.hint}</div>
                  </button>
                ))}
              </div>
            </>
          )}

          {/* ---------------------------------------------------------- 2 */}
          {step === 2 && (
            <div className="flex flex-col gap-4">
              <CardHeader title={`2 · ${type === 'patch' ? 'Patch source' : 'Upload artifact'}`} />

              {type === 'patch' && (
                <div className="grid gap-2" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(240px, 1fr))' }}>
                  {[
                    ['package_file', 'Install a patch file', os === 'windows' ? '.msu / .msp update package' : '.deb / .rpm package'],
                    ['update_packages', 'Update selected packages', os === 'windows' ? 'Specific KB ids via Windows Update' : 'Only the packages you name (apt / dnf / yum)'],
                    ['update_all', 'Update all approved packages', 'System-wide — needs explicit approval'],
                  ].map(([id, t, h]) => (
                    <button key={id} onClick={() => setPatchMode(id)} aria-pressed={patchMode === id}
                      className="text-left rounded-lg p-3"
                      style={{ background: patchMode === id ? 'rgba(23,201,124,0.08)' : 'rgba(255,255,255,0.03)',
                        border: `1px solid ${patchMode === id ? 'rgba(23,201,124,0.5)' : 'rgba(255,255,255,0.07)'}` }}>
                      <div className="text-xs font-semibold text-white">{t}</div><div className="text-[10.5px] text-white/40 mt-1">{h}</div>
                    </button>
                  ))}
                </div>
              )}

              <div className="flex gap-4 items-center">
                <span className="text-[11px] text-white/40">Target OS</span>
                {['windows', 'linux'].map((o) => (
                  <label key={o} className="flex items-center gap-2 text-xs text-white/80 cursor-pointer capitalize">
                    <input type="radio" name="os" className="accent-[#17c97c]" checked={os === o} onChange={() => setOs(o)} />{o}
                  </label>
                ))}
              </div>

              {needsUpload && (
                <>
                  <div>
                    <label style={label}>
                      {type === 'folder' ? 'Folder' : type === 'file' ? 'File' : `Package (${((type === 'patch' ? PATCH_EXT : APP_EXT)[os]).join(' ')})`}
                    </label>
                    {type === 'folder' ? (
                      <input type="file" className="inp" webkitdirectory="" directory="" multiple
                        onChange={(e) => chooseFolder(e.target.files)} aria-label="Choose folder" />
                    ) : (
                      <input type="file" className="inp" onChange={(e) => choosePackageFile(e.target.files[0])} aria-label="Choose file"
                        accept={type === 'file' ? undefined : [...new Set(Object.values(type === 'patch' ? PATCH_EXT : APP_EXT).flat())].join(',')} />
                    )}
                    {pick && (
                      <div className="text-[11px] text-white/50 mt-2 font-mono">
                        {pick instanceof FileList
                          ? `${pick.length} files · ${fmtBytes(Array.from(pick).reduce((n, f) => n + f.size, 0))} (limit ${MAX_FOLDER_FILES} files / ${MAX_UPLOAD_MB} MB)`
                          : `${pick.name} · ${fmtBytes(pick.size)} (limit ${MAX_UPLOAD_MB} MB)`}
                      </div>
                    )}
                  </div>
                  <div className="grid gap-3" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(240px, 1fr))' }}>
                    <Input label={type === 'application' ? 'Application name' : 'Name'} value={name} onChange={(e) => setName(e.target.value)} placeholder="e.g. 7-Zip 24.08" />
                    <Input label="Description (optional)" value={desc} onChange={(e) => setDesc(e.target.value)} />
                  </div>

                  {!artifact && (
                    <div className="flex items-center gap-3">
                      <button className="btn-accent" disabled={!pick || uploading || !name.trim()} onClick={doUpload}>
                        {uploading ? <><Spinner size={13} color="#051a0e" /> {upload?.phase === 'hashing' ? 'Computing SHA-256…' : 'Uploading…'}</> : 'Upload artifact'}
                      </button>
                      {uploading && <button className="btn-ghost" onClick={() => abortRef.current?.abort()}>Cancel upload</button>}
                    </div>
                  )}
                  {uploading && upload?.phase === 'uploading' && (
                    <div>
                      <ProgressBar value={pct} color="#4d9bff" />
                      <div className="text-[10.5px] text-white/40 mt-1 font-mono">
                        {pct}% · {fmtBytes(upload.loaded)} / {fmtBytes(upload.total)}{upload.file ? ` · ${upload.file}` : ''}
                      </div>
                    </div>
                  )}
                  {artifact && (
                    <Notice tone="info">
                      Uploaded and registered · <span className="font-mono">{artifact.name}</span> · {fmtBytes(artifact.size)} ·
                      SHA-256 <span className="font-mono">{artifact.sha256.slice(0, 16)}…</span> — re-verified by the server before anything runs.
                    </Notice>
                  )}
                </>
              )}

              {type === 'patch' && patchMode === 'update_packages' && (
                <div>
                  <label style={label}>{os === 'windows' ? 'KB ids' : 'Package names'} (comma / space / newline separated)</label>
                  <textarea className="inp" rows={3} value={packagesText} onChange={(e) => setPackagesText(e.target.value)}
                    placeholder={os === 'windows' ? 'KB5034441, KB5034765' : 'openssl libssl3 curl'} style={{ resize: 'vertical' }} />
                  <FieldError>{parsedPkgs.error}</FieldError>
                  <div className="text-[10.5px] text-white/30 mt-1">Linux: only listed packages that are already installed are upgraded.</div>
                </div>
              )}
              {type === 'patch' && patchMode === 'update_all' && (
                <Notice tone="warn">
                  This updates <b>every</b> eligible package on each selected computer. Nothing runs until you tick the explicit approval in the next step and confirm at the end.
                </Notice>
              )}
            </div>
          )}

          {/* ---------------------------------------------------------- 3 */}
          {step === 3 && (
            <div className="flex flex-col gap-4">
              <CardHeader title="3 · Configure" />

              {(type === 'application' || (type === 'patch' && patchMode === 'package_file')) && (
                <>
                  <div>
                    <Input label={os === 'windows' ? 'Silent-install arguments' : 'Installer arguments (optional)'} value={args}
                      onChange={(e) => setArgs(e.target.value)}
                      placeholder={os === 'windows' ? (fileExt === '.exe' ? 'required, e.g. /S' : 'default: ' + (fileExt === '.msu' ? '/quiet /norestart' : '/qn /norestart')) : 'passed to the script, if any'} />
                    <FieldError>{argsErr}</FieldError>
                    <div className="flex flex-wrap gap-2 mt-2">
                      {(ARG_PRESETS[os][fileExt] || []).map((p) => <button key={p} className="btn-ghost" style={{ padding: '3px 9px', fontSize: 10.5 }} onClick={() => setArgs(p)}>{p}</button>)}
                    </div>
                    <div className="text-[10.5px] text-white/30 mt-1">Arguments are stored in the deployment record and logs — never put passwords or license keys here.</div>
                  </div>
                  <Input label={os === 'windows' ? 'Detection name for verification (optional)' : 'Package name for verification (optional)'}
                    value={verifyName} onChange={(e) => setVerifyName(e.target.value)}
                    placeholder={os === 'windows' ? 'Name as shown in Apps & Features, or a KB id' : 'dpkg / rpm package name'} />
                  {fileExt === '.sh' && (
                    <Check checked={allowScript} onChange={setAllowScript} label="I authorise running this shell script as root on the selected computers"
                      hint="Scripts execute with administrator rights. It is only run if its SHA-256 matches the uploaded file." />
                  )}
                  {fileExt === '.appimage' && <Notice tone="info">AppImages are copied to /opt/syntrix-apps with mode 0755 — they are not executed.</Notice>}
                </>
              )}

              {type === 'patch' && patchMode === 'update_all' && (
                <Check checked={fullApproved} onChange={setFullApproved}
                  label="I approve a system-wide update on every selected computer"
                  hint={os === 'windows' ? 'Security, Critical and Rollup updates from the host’s configured update source.' : 'apt: safe upgrade · dnf/yum: update all packages.'} />
              )}

              {needsDest && (
                <>
                  <div>
                    <Input label={type === 'file' ? 'Destination directory' : 'Destination directory (folder contents are copied into it)'}
                      value={destPath} onChange={(e) => setDestPath(e.target.value)} placeholder={os === 'windows' ? 'C:\\Labs\\Resources' : '/opt/lab/resources'} />
                    <FieldError>{destPath ? destCheck.error : null}</FieldError>
                    {destCheck.value && destCheck.value !== destPath.trim() && <div className="text-[10.5px] text-white/35 mt-1">Will use: <span className="font-mono">{destCheck.value}</span></div>}
                  </div>
                  {type === 'file' && (
                    <div>
                      <Input label="Rename on target (optional)" value={destName} onChange={(e) => setDestName(e.target.value)} placeholder={artifact?.filename} />
                      <FieldError>{nameErr}</FieldError>
                    </div>
                  )}
                  <Check checked={overwrite} onChange={setOverwrite} label="Overwrite existing files"
                    hint={type === 'file' ? 'Off: an existing file is left untouched and that computer is reported as “Skipped”.' : 'Off: files that already exist are left untouched.'} />
                  {type === 'folder' && (
                    <Check checked={merge} onChange={setMerge} label="Merge into an existing destination folder"
                      hint="Off: the deployment fails on any computer where the destination exists and is not empty. Nothing is ever deleted." />
                  )}
                  {os === 'linux' && (
                    <div style={{ maxWidth: 240 }}>
                      <Input label="File mode (optional, octal)" value={fileMode} onChange={(e) => setFileMode(e.target.value)} placeholder="0644" />
                      <div className="text-[10.5px] text-white/30 mt-1">Browser uploads carry no POSIX permissions, so modes are set explicitly rather than “preserved”. Blank = target default.</div>
                    </div>
                  )}
                  {os === 'windows' && <div className="text-[10.5px] text-white/30">Windows: files inherit the destination folder’s ACL.</div>}
                </>
              )}

              {(type === 'application' || type === 'patch') && (
                <Check checked={reboot} onChange={setReboot} label="Reboot the computer after a successful install"
                  hint="Off by default. Students’ unsaved work on a rebooted PC is lost." />
              )}
            </div>
          )}

          {/* ---------------------------------------------------------- 4 */}
          {step === 4 && (
            <>
              <CardHeader title="4 · Select target computers" />
              <DeviceMatrix devices={devices} targetOs={os} selected={selected} onChange={setSelected}
                isHod={isHod} labScope={labScope} onLabScope={setLabScope} labs={labs} />
            </>
          )}

          {/* ---------------------------------------------------------- 5 */}
          {step === 5 && (
            <>
              <CardHeader title="5 · Review" />
              <table className="w-full text-xs"><tbody>
                {[
                  ['Type', `${type}${type === 'patch' ? ` · ${patchMode.replace('_', ' ')}` : ''}`],
                  ['Target OS', os],
                  ['Artifact', needsUpload ? artifactLabel : (patchMode === 'update_packages' ? parsedPkgs.items.join(', ') : 'System-wide update')],
                  ...(artifact ? [['SHA-256', artifact.sha256]] : []),
                  ...(needsDest ? [['Destination', destCheck.value + (type === 'file' ? ` (${destName || artifact?.filename})` : '')]] : []),
                  ...(args ? [['Arguments', args]] : []), ...(verifyName ? [['Verify as', verifyName]] : []),
                  ...(needsDest ? [['Overwrite', overwrite ? 'yes' : 'no'], ...(type === 'folder' ? [['Merge', merge ? 'yes' : 'no (fail if not empty)']] : [])] : []),
                  ['Reboot after', reboot ? 'YES' : 'no'],
                  ['Target computers', `${selected.length} (${offlineCount} currently offline)`],
                ].map(([k, v]) => (
                  <tr key={k} className="border-t" style={{ borderColor: 'rgba(255,255,255,0.05)' }}>
                    <td className="py-2 pr-4 text-white/40 w-40 align-top">{k}</td><td className="py-2 font-mono text-white/85 break-all">{v}</td>
                  </tr>
                ))}
              </tbody></table>
              {offlineCount > 0 && <div className="mt-3"><Notice>Offline computers are not attempted; they are reported as “Unreachable” and can be retried from the monitor.</Notice></div>}
              {reboot && <div className="mt-3"><Notice tone="err">Selected computers will be rebooted immediately after install.</Notice></div>}
            </>
          )}

          {err && <div className="mt-3"><Notice tone="err">{err}</Notice></div>}
        </div>
      </Card>

      {/* nav */}
      <div className="flex items-center gap-2">
        {step > 1 && <button className="btn-ghost" onClick={() => setStep((s) => s - 1)} disabled={uploading}>← Back</button>}
        <div className="flex-1" />
        {problem && step > 1 && <span className="text-[11px] text-white/35">{problem}</span>}
        {step < 5 && <button className="btn-accent" disabled={!!problem || uploading} onClick={next}>Next →</button>}
        {step === 5 && <button className="btn-accent" onClick={() => { setAck(false); setTyped(''); setConfirmOpen(true); }}>Deploy…</button>}
      </div>

      {/* 6 · explicit confirmation */}
      {confirmOpen && (
        <Modal title="Confirm deployment" onClose={() => !submitting && setConfirmOpen(false)} width="max-w-lg"
          footer={<>
            <button className="btn-ghost" disabled={submitting} onClick={() => setConfirmOpen(false)}>Cancel</button>
            <button className="btn-accent" disabled={submitting || !ack || (needsTyped && typed !== 'UPDATE ALL')} onClick={submit}>
              {submitting ? <Spinner size={13} color="#051a0e" /> : null} Deploy to {selected.length} computer{selected.length === 1 ? '' : 's'}
            </button>
          </>}>
          <div className="text-xs text-white/70 leading-relaxed mb-3">
            You are about to <b>{type === 'application' ? 'install' : type === 'patch' ? 'patch' : 'copy files to'}</b> {selected.length} {os} computer{selected.length === 1 ? '' : 's'}
            {needsDest ? <> at <span className="font-mono">{destCheck.value}</span></> : null}.
            {' '}This starts immediately and cannot be undone automatically.
          </div>
          <div className="flex flex-col gap-3">
            <Check checked={ack} onChange={setAck} label="I understand and authorise this deployment" />
            {needsTyped && <Input label='Type "UPDATE ALL" to approve a system-wide update' value={typed} onChange={(e) => setTyped(e.target.value)} />}
          </div>
        </Modal>
      )}
    </div>
  );
}
