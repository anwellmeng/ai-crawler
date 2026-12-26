// The questions Results asks before something that costs money or reaches all three.
import { useEffect, useState } from 'react';
import { api, ApiError, type PassAction, type PassPreview, type Run } from '../api';
import { useSession } from '../context';
import { passSlot, passWords, saveRefused, startPass, type ResultsMemory } from '../results';
import { Confirm, Problem } from '../ui';
import { plural } from '../words';

export interface Asked { at: string; action: PassAction; urls: string[] | null; opener: HTMLElement }

/** What a retry or a refresh would do and cost; nothing starts until Start. */
export function PassAsk({ run, memory, asked, close }: { run: Run; memory: ResultsMemory; asked: Asked; close: () => void }) {
  const session = useSession();
  const [preview, setPreview] = useState<PassPreview>();
  const [error, setError] = useState<string>();
  const busy = session.starting.has(passSlot(run.id));
  const { action, urls } = asked;
  const queued = preview ? preview.websites + preview.updated : 0;

  useEffect(() => {
    let here = true;
    api.passPreview(run.id, action, urls).then(
      (reply) => { if (here) setPreview(reply); },
      (failure: unknown) => { if (here && failure instanceof ApiError) setError(failure.message); },
    );
    return () => { here = false; };
  }, [run.id, action, urls]);

  const cancel = () => { close(); asked.opener.focus(); };
  async function start() {
    setError(undefined);
    setError(await startPass(session, run.id, memory, action, urls, run));
  }
  return (
    <div className="asking-pass">
      <Problem error={error} />
      {preview && queued > 0 && !busy && (
        <Confirm question={passWords(action, preview)} yes="Start" onYes={() => void start()} onNo={cancel} />
      )}
      {(!preview || queued === 0 || busy) && (
        <div className="note">
          <span role="status">{busy ? 'Starting…' : preview ? passWords(action, preview) : error ? 'Nothing was started.' : 'Looking up the cost…'}</span>
          {!busy && <button type="button" autoFocus onClick={cancel}>Cancel</button>}
        </div>
      )}
    </div>
  );
}

/** The websites that turned our server away, to try from a computer. */
export function Refused({ run, count }: { run: string; count: number }) {
  const [error, setError] = useState<string>();
  const [saving, setSaving] = useState(false);
  async function save() {
    if (saving) return;
    setSaving(true);
    setError(undefined);
    try {
      await saveRefused(run);
    } catch (failure) {
      if (!(failure instanceof ApiError)) throw failure;
      setError(failure.message);
    }
    setSaving(false);
  }
  return (
    <div className="box">
      <p><b>{plural(count, 'website')} refused our server.</b> Open the file in the desktop app to try them from your computer.</p>
      <div className="row"><button type="button" aria-busy={saving} onClick={() => void save()}>Save these websites</button></div>
      <Problem error={error} />
    </div>
  );
}
