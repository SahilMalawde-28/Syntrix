// src/pages/DeploymentsPage.jsx — dedicated route: /deployments
import React, { useCallback, useEffect, useState } from 'react';
import PageShell from '../components/layout/PageShell';
import { Card, Spinner } from '../components/ui';
import DeploymentWizard from '../components/deployments/DeploymentWizard';
import DeploymentMonitor from '../components/deployments/DeploymentMonitor';
import { DeployIcon, Notice } from '../components/deployments/shared';
import { fetchDevices } from '../api/deployments';

const ALLOWED = ['hod', 'lab_incharge'];
const STORAGE_KEY = 'syntrix_deployments_page_state_v1';

function readPersistedState() {
  try {
    const raw = sessionStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

function writePersistedState(nextState) {
  try {
    sessionStorage.setItem(STORAGE_KEY, JSON.stringify(nextState));
  } catch {
    // Ignore storage quota or private mode errors
  }
}

export default function DeploymentsPage({ profile }) {
  const persisted = readPersistedState();

  const [tab, setTab] = useState(persisted?.tab === 'monitor' ? 'monitor' : 'new');
  const [devices, setDevices] = useState([]);
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState('');
  const [selectedJob, setSelectedJob] = useState(persisted?.selectedJob ?? null);
  const [wizardKey, setWizardKey] = useState(persisted?.wizardKey ?? 0);

  useEffect(() => {
    writePersistedState({
      tab,
      selectedJob,
      wizardKey,
    });
  }, [tab, selectedJob, wizardKey]);

  const load = useCallback(async () => {
    try {
      setDevices(await fetchDevices());
      setErr('');
    } catch (e) {
      setErr(e.message);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
    const t = setInterval(load, 15000);
    return () => clearInterval(t);
  }, [load]);

  const handleTabChange = (nextTab) => {
    setTab(nextTab);
    writePersistedState({
      tab: nextTab,
      selectedJob,
      wizardKey,
    });
  };

  const handleSelectJob = (jobId) => {
    setSelectedJob(jobId);
    writePersistedState({
      tab,
      selectedJob: jobId,
      wizardKey,
    });
  };

  const handleCreatedJob = (jobId) => {
    const nextWizardKey = wizardKey + 1;
    setSelectedJob(jobId);
    setTab('monitor');
    setWizardKey(nextWizardKey);
    writePersistedState({
      tab: 'monitor',
      selectedJob: jobId,
      wizardKey: nextWizardKey,
    });
  };

  const allowed = profile && ALLOWED.includes(profile.role);
  const isLabUserWithoutLab = profile?.role === 'lab_incharge' && !profile.assigned_lab;

  return (
    <PageShell
      title="Software & File Deployment"
      domain="deploy"
      icon={DeployIcon}
      color="#17c97c"
      description="Deploy applications, patches, files and folders to the computers in your laboratory"
    >
      {!allowed ? (
        <Card hover={false}>
          <div className="card-body">
            <Notice tone="err">Deployments are available to the HOD and Lab In-Charge roles only.</Notice>
          </div>
        </Card>
      ) : isLabUserWithoutLab ? (
        <Notice tone="err">
          Your account has no assigned laboratory, so no computers can be targeted. Ask the HOD to assign one.
        </Notice>
      ) : (
        <>
          <div className="flex gap-2" role="tablist">
            {[
              ['new', 'New deployment'],
              ['monitor', 'Deployments & progress'],
            ].map(([id, label]) => (
              <button
                key={id}
                role="tab"
                aria-selected={tab === id}
                onClick={() => handleTabChange(id)}
                className={tab === id ? 'btn-accent' : 'btn-ghost'}
              >
                {label}
              </button>
            ))}
          </div>

          {err && <Notice tone="err">Could not load the device inventory: {err}</Notice>}

          {loading ? (
            <div className="py-10 flex justify-center">
              <Spinner />
            </div>
          ) : tab === 'new' ? (
            <DeploymentWizard
              key={wizardKey}
              profile={profile}
              devices={devices}
              onCreated={handleCreatedJob}
            />
          ) : (
            <DeploymentMonitor
              devices={devices}
              selectedJobId={selectedJob}
              onSelect={handleSelectJob}
            />
          )}
        </>
      )}
    </PageShell>
  );
}