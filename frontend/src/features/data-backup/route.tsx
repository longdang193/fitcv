import React, { useEffect, useRef, useState } from "react";
import { Button, ErrorState, LoadingState, Notice } from "../../components";
import { apiClient, ApiClientError, getApiErrorMessage } from "../../lib/api-client";
import "./data-backup.css";

type DataStatus = {
  storage: {
    data_root: string;
    database_path: string;
    database_size_bytes: number;
    database_schema_version: number | null;
    database_integrity: string | null;
    last_backup_at: string | null;
  };
  active_work_reasons: string[];
  storage_notice?: string | null;
  capabilities: { can_backup: boolean; can_import: boolean; can_relocate: boolean; folder_picker: boolean };
};
type Backup = { filename: string; size_bytes: number; created_at: string; download_url: string };
type Preview = {
  preview_id: string;
  filename: string;
  size_bytes: number;
  created_at: string;
  db_schema_version: number;
  app_version: string;
  database_size_bytes: number;
  suggested_destination: string;
};
type Restart = { restart_required: true; destination: string };
type Action = "load" | "backup" | "preview" | "discard" | "restore" | "relocate" | "folder";

export function formatBackupSize(bytes: number) {
  if (!Number.isFinite(bytes) || bytes < 0) return "Unknown";
  if (bytes < 1024) return `${bytes} B`;
  const unit = Math.min(3, Math.floor(Math.log(bytes) / Math.log(1024)));
  return `${(bytes / (1024 ** unit)).toFixed(1)} ${["B", "KiB", "MiB", "GiB"][unit]}`;
}

function formatDate(value: string | null) {
  if (!value) return "Not yet recorded";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

// Never follow an arbitrary URL supplied in a response. Large archives are streamed
// by the browser's own download manager, not materialized in a JS Blob.
export function backupDownloadHref(backup: Backup, origin: string): string {
  const url = new URL(backup.download_url, origin);
  if (url.origin !== origin || url.username || url.password || url.search || url.hash
      || !url.pathname.startsWith("/local/data/backups/")
      || !backup.filename || /[\\/]/.test(backup.filename)
      || decodeURIComponent(url.pathname.slice("/local/data/backups/".length)) !== backup.filename) {
    throw new Error("FitCV returned an invalid backup download link.");
  }
  return url.href;
}

function downloadBackup(backup: Backup) {
  const link = document.createElement("a");
  link.href = backupDownloadHref(backup, window.location.origin);
  link.download = backup.filename;
  document.body.appendChild(link);
  try { link.click(); } finally { link.remove(); }
}

function TransferIcon({ upload = false }: { upload?: boolean }) {
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" width="18" height="18" aria-hidden="true">
    {upload ? <path d="M12 17V4m-5 5 5-5 5 5M4 17v4h16v-4" /> : <path d="M12 3v13m-5-5 5 5 5-5M4 17v4h16v-4" />}
  </svg>;
}

export const DataBackupPage: React.FC = () => {
  const [status, setStatus] = useState<DataStatus | null>(null);
  const [localOnly, setLocalOnly] = useState(false);
  const [action, setAction] = useState<Action | null>("load");
  const [error, setError] = useState("");
  const [backup, setBackup] = useState<Backup | null>(null);
  const [downloadHref, setDownloadHref] = useState("");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [moving, setMoving] = useState(false);
  const [destination, setDestination] = useState("");
  const [restart, setRestart] = useState<Restart | null>(null);
  const lock = useRef(false);
  const archiveInput = useRef<HTMLInputElement>(null);

  async function load() {
    try {
      const result = await apiClient.get<DataStatus>("/local/data/status");
      setStatus(result.data);
      setLocalOnly(false);
    } catch (e) {
      setStatus(null);
      if (e instanceof ApiClientError && e.status === 404) {
        setLocalOnly(true);
      } else {
        setLocalOnly(false);
        throw e;
      }
    }
  }

  async function perform(kind: Action, work: () => Promise<void>) {
    if (lock.current || restart) return;
    lock.current = true;
    setAction(kind);
    setError("");
    try { await work(); }
    catch (e) { setError(getApiErrorMessage(e, "Data & Backup request failed.")); }
    finally { lock.current = false; setAction(null); }
  }

  useEffect(() => { void perform("load", load); }, []);
  const busy = action !== null || restart !== null;

  const createBackup = () => void perform("backup", async () => {
    const { data } = await apiClient.post<Backup>("/local/data/backups");
    const href = backupDownloadHref(data, window.location.origin);
    setBackup(data);
    setDownloadHref(href);
    setStatus(value => value && ({ ...value, storage: { ...value.storage, last_backup_at: data.created_at } }));
    downloadBackup(data);
  });

  const inspectArchive = (file: File) => void perform("preview", async () => {
    const form = new FormData();
    form.set("archive", file);
    const { data } = await apiClient.post<Preview>("/local/data/import/preview", form);
    setPreview(data);
    setDestination(data.suggested_destination);
  });

  const discardPreview = () => void perform("discard", async () => {
    if (!preview) return;
    await apiClient.delete(`/local/data/import/preview/${encodeURIComponent(preview.preview_id)}`);
    setPreview(null);
    setDestination("");
  });

  const browse = () => void perform("folder", async () => {
    const { data } = await apiClient.post<{ path: string | null }>("/local/folder-picker");
    if (data.path) setDestination(data.path);
  });

  const restore = () => void perform("restore", async () => {
    if (!preview || !destination.trim()) return;
    const { data } = await apiClient.post<Restart>("/local/data/import/confirm", {
      preview_id: preview.preview_id, destination: destination.trim(),
    });
    setRestart(data);
    setPreview(null);
  });

  const relocate = () => void perform("relocate", async () => {
    if (!destination.trim()) return;
    const form = new FormData();
    form.set("destination", destination.trim());
    const { data } = await apiClient.post<Restart>("/local/data/relocate", form);
    setRestart(data);
    setMoving(false);
  });

  const pathField = (label: string, hint: string, allowBrowse = false) => <div className="data-backup-path-field">
    <label className="field-group">
      <span className="field-label">{label}</span>
      <input className="field-input" value={destination} disabled={busy} onChange={event => setDestination(event.target.value)} />
    </label>
    {allowBrowse && status?.capabilities.folder_picker && <Button disabled={busy} onClick={browse}>Browse…</Button>}
    <p className="field-hint">{hint}</p>
  </div>;

  return <div className="content-container data-backup-page">
    <div className="page-head">
      <div><p className="eyebrow">Application</p><h2>Data &amp; Backup</h2>
        <p>Manage your local FitCV database and workspace backups.</p></div>
      <Button disabled={busy} onClick={() => void perform("load", load)}>Reload</Button>
    </div>
    {!status ? (
      action === "load" ? <LoadingState message="Loading Data & Backup..." /> :
      localOnly ? <Notice>Data &amp; Backup is available only in the local FitCV application.</Notice> :
      <ErrorState title="Failed to load Data & Backup" message={error || "Storage information could not be loaded."}
        onRetry={() => void perform("load", load)} />
    ) : <div className="data-backup-stack">
      {error && <Notice variant="error">{error}</Notice>}
      {status.storage_notice && <Notice variant="warn">{status.storage_notice}</Notice>}
      {restart && <Notice variant="success">FitCV will stop to prepare the workspace at <strong>{restart.destination}</strong>.
        Start FitCV again to finish the operation. Your current workspace is preserved.</Notice>}
      {status.active_work_reasons.length > 0 && <Notice variant="warn">
        Some data operations are unavailable while FitCV has active work.
        <ul className="data-backup-reasons">{status.active_work_reasons.map((reason, index) => <li key={index}>{reason}</li>)}</ul>
        Reload when the work finishes.
      </Notice>}
      <section className="section-card data-backup-section" aria-labelledby="data-location-title">
        <h3 id="data-location-title">Database Location</h3>
        <div className="data-backup-location">
          <code>{status.storage.database_path}</code>
        </div>
        <dl className="data-backup-meta">
          <div><dt>Database size</dt><dd>{formatBackupSize(status.storage.database_size_bytes)}</dd></div>
          <div><dt>Schema version</dt><dd>{status.storage.database_schema_version ?? "Unknown"}</dd></div>
          <div><dt>Integrity</dt><dd>{status.storage.database_integrity === "not_checked" ? "Not checked" : status.storage.database_integrity || "Not checked"}</dd></div>
        </dl>
        <p className="data-backup-copy">The database is stored in your FitCV workspace. Changing its location moves the entire workspace, not just the database file.</p>
        {!moving && <div className="data-backup-actions">
          <Button disabled={busy || !status.capabilities.can_relocate || !!preview} onClick={() => { setDestination(""); setMoving(true); }}>Change location</Button>
        </div>}
        {moving && <div className="data-backup-form">
          {pathField("New workspace location", "Choose an empty or new folder. FitCV will stop; start it again to finish the move.", true)}
          <div className="data-backup-actions">
            <Button disabled={busy} onClick={() => { setMoving(false); setDestination(""); }}>Cancel</Button>
            <Button variant="primary" loading={action === "relocate"} disabled={busy || !status.capabilities.can_relocate || !destination.trim()} onClick={relocate}>Move and stop FitCV</Button>
          </div>
        </div>}
      </section>

      <section className="section-card data-backup-section" aria-labelledby="backup-title">
        <h3 id="backup-title">Backups</h3>
        <p className="data-backup-copy">Save a portable backup of your database, local configuration, candidate profile and completed-run artifacts. Credentials stored outside the workspace are not included. Backups can contain private candidate data and generated CVs; keep them somewhere secure.</p>
        <dl className="data-backup-meta"><div><dt>Last backup</dt><dd>{formatDate(status.storage.last_backup_at)}</dd></div></dl>
        <div className="data-backup-actions">
          <Button variant="primary" icon={<TransferIcon />} loading={action === "backup"} disabled={busy || !status.capabilities.can_backup || moving || !!preview} onClick={createBackup}>
            Download Backup
          </Button>
          <Button icon={<TransferIcon upload />} loading={action === "preview"} disabled={busy || !status.capabilities.can_import || moving || !!preview} onClick={() => archiveInput.current?.click()}>
            Import Backup
          </Button>
          <input ref={archiveInput} type="file" accept=".fitcv.zip,.zip,application/zip" hidden aria-label="Choose FitCV backup archive"
            disabled={busy || !status.capabilities.can_import || moving || !!preview} onChange={event => {
              const file = event.target.files?.[0];
              event.target.value = "";
              if (file) inspectArchive(file);
            }} />
        </div>
        {action === "backup" && <Notice>Creating the backup. Large workspaces may take a while.</Notice>}
        {action === "preview" && <Notice>Validating your archive before restoration. Your current workspace is unchanged.</Notice>}
        {backup && <Notice variant="success">
          Backup prepared: {backup.filename} ({formatBackupSize(backup.size_bytes)}).
          {" "}<a href={downloadHref} download={backup.filename}>Download again</a>
        </Notice>}
        {preview && <div className="data-backup-form" aria-labelledby="backup-review-title">
          <h4 id="backup-review-title">Review backup before importing</h4>
          <div className="data-backup-location"><code>{preview.filename}</code></div>
          <dl className="data-backup-meta">
            <div><dt>Created</dt><dd>{formatDate(preview.created_at)}</dd></div>
            <div><dt>Archive size</dt><dd>{formatBackupSize(preview.size_bytes)}</dd></div>
            <div><dt>Database size</dt><dd>{formatBackupSize(preview.database_size_bytes)}</dd></div>
            <div><dt>Schema version</dt><dd>{preview.db_schema_version}</dd></div>
            <div><dt>FitCV version</dt><dd>{preview.app_version}</dd></div>
          </dl>
          <Notice>Restore to a new workspace folder. Your existing database will not be overwritten. FitCV will stop when you confirm.</Notice>
          {pathField("Restore to new workspace", "Enter a new folder that does not exist yet.")}
          <div className="data-backup-actions">
            <Button loading={action === "discard"} disabled={busy} onClick={discardPreview}>Cancel import</Button>
            <Button variant="primary" loading={action === "restore"} disabled={busy || !status.capabilities.can_import || !destination.trim()} onClick={restore}>Restore and stop FitCV</Button>
          </div>
        </div>}
      </section>
    </div>}
  </div>;
};

export const route = { id: "data-backup", path: "#/settings/data-backup", title: "Data & Backup", group: "settings" as const, order: 38, component: DataBackupPage };
export default route;
