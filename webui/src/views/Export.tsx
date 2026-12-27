// The files Results can save: the mailing list, earlier ones again, and the website report.
import { useState } from 'react';
import { api, ApiError } from '../api';
import { useLoad, useSession } from '../context';
import { closeExport, previewExport, previewWords, saveExport, STILL_GOING } from '../exports';
import { addressCount, saveFile, type ResultsMemory } from '../results';
import { Problem, useReturnFocus } from '../ui';
import { day, plural } from '../words';

export function ExportArea({ run, memory, change, ticked, going }: {
  run: string; memory: ResultsMemory; change: () => void; ticked: string[]; going: boolean;
}) {
  const session = useSession();
  const found = memory.export?.stale ? undefined : memory.export;
  const preview = found?.preview;
  // The card goes with Cancel, and after a save.
  const [opener, backToOpener] = useReturnFocus<HTMLButtonElement>(!!(found && preview));
  const start = () => {
    if (!ticked.length) {
      memory.export = undefined;
      memory.said = { bad: true, text: 'Tick at least one address first.' };
      return change();
    }
    void previewExport(session, run, memory, ticked);
  };
  return (
    <>
      <p className="small">Saves a CSV. No email is sent.</p>
      <div className="row">
        <button ref={opener} type="button" className="primary" disabled={going || !!memory.export?.busy}
                aria-busy={!!found?.busy && !preview} onClick={start}>Export mailing list…</button>
        {going && <span className="small">{STILL_GOING}</span>}
      </div>
      {found && !preview && found.busy && <p className="small" role="status">Counting…</p>}
      {found && !preview && <Problem error={found.error} />}
      {found && preview && (
        <div className="note export-card" role="group" aria-label="Export preview">
          {found.changed && <p role="alert"><b>Something changed since the preview. Check the new numbers.</b></p>}
          {previewWords(preview).map((line) => <p key={line}>{line}</p>)}
          {found.checking !== undefined && <p role="status">Checking mail domains: {plural(found.checking, 'domain')} left…</p>}
          <Problem error={found.error} />
          <div className="row">
            <button type="button" className="primary" disabled={going || found.busy || !preview.total}
                    aria-busy={found.busy} onClick={() => { backToOpener(); void saveExport(session, run, memory); }}>Save CSV</button>
            <button type="button" disabled={found.sent} onClick={() => { backToOpener(); closeExport(memory); change(); }}>Cancel</button>
          </div>
        </div>
      )}
    </>
  );
}

export function PastExports({ run, round }: { run: string; round: number }) {
  const loaded = useLoad(`exports:${run}`, () => api.exports(run), round);
  const [error, setError] = useState<string>();
  const [saving, setSaving] = useState<string>();
  const list = loaded.data?.exports ?? [];

  async function download(file: string, name: string) {
    if (saving) return;
    setSaving(file);
    setError(undefined);
    try {
      saveFile({ ...(await api.exportFile(file)), name });
    } catch (failure) {
      if (!(failure instanceof ApiError)) throw failure;
      setError(failure.message);
      loaded.reload();
    }
    setSaving(undefined);
  }

  return (
    <>
      <Problem error={loaded.error} retry={loaded.reload} />
      {list.length > 0 && (
        <div className="box past">
          <h2>This search's exports</h2>
          <Problem error={error} />
          <ul>
            {list.map((file) => (
              <li key={file.id} className="row">
                <span>{day(file.created_at)} · {addressCount(file.written)} · {file.file_name}</span>
                {file.available ? (
                  <button type="button" aria-busy={saving === file.id} aria-label={`Download again: ${file.file_name} of ${day(file.created_at)}`}
                          onClick={() => void download(file.id, file.file_name)}>Download again</button>
                ) : <span className="muted small">No longer available</span>}
              </li>
            ))}
          </ul>
        </div>
      )}
    </>
  );
}

export function ReportButton({ run, going }: { run: string; going: boolean }) {
  const [error, setError] = useState<string>();
  const [saving, setSaving] = useState(false);
  async function save() {
    if (saving) return;
    setSaving(true);
    setError(undefined);
    try {
      saveFile(await api.reportFile(run));
    } catch (failure) {
      if (!(failure instanceof ApiError)) throw failure;
      setError(failure.message);
    }
    setSaving(false);
  }
  return (
    <>
      <div className="row">
        <button type="button" disabled={going} aria-busy={saving} onClick={() => void save()}>Export website report</button>
        {going && <span className="small">{STILL_GOING}</span>}
      </div>
      <Problem error={error} />
    </>
  );
}
