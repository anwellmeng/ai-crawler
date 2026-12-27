import { useRef, useState, type FormEvent } from 'react';
import { api, ApiError } from '../api';
import { useLoad, useRestoreScroll, useSession } from '../context';
import { Confirm, Heading, Problem, useReturnFocus } from '../ui';
import { day } from '../words';
import { Blocks } from './Blocks';

type Note = { good: boolean; text: string } | undefined;
const message = (failure: unknown) => (failure instanceof Error ? failure.message : 'Something went wrong.');
const Said = ({ note }: { note: Note }) =>
  note ? <p className={note.good ? 'done' : 'error'} role={note.good ? 'status' : 'alert'}>{note.text}</p> : null;

function ClaudeKey() {
  const status = useLoad('key', api.key);
  const input = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState<'save' | 'remove'>();
  const [removing, setRemoving] = useState(false);
  const [removeButton, backToRemove] = useReturnFocus<HTMLButtonElement>(removing);
  const [note, setNote] = useState<Note>();

  async function save(event: FormEvent) {
    event.preventDefault();
    const field = input.current;
    if (!field || busy) return;
    const key = field.value.trim();
    if (!key) {
      setNote({ good: false, text: 'Paste your Claude key first.' });
      field.focus();
      return;
    }
    field.value = '';
    setBusy('save');
    setNote(undefined);
    try {
      status.set(await api.saveKey(key));
      setNote({ good: true, text: 'Key saved.' });
    } catch (failure) {
      // The service's words for an invalid body are not for people.
      const text = message(failure);
      setNote({ good: false, text: text === 'Invalid input' ? "That doesn't look like a Claude key." : text });
    } finally {
      setBusy(undefined);
    }
  }

  async function remove() {
    setRemoving(false);
    setBusy('remove');
    setNote(undefined);
    try {
      status.set(await api.removeKey());
      setNote({ good: true, text: 'Key removed.' });
    } catch (failure) {
      setNote({ good: false, text: message(failure) });
    } finally {
      setBusy(undefined);
    }
  }

  const key = status.data;
  return (
    <section className="box" aria-labelledby="key-title">
      <h2 id="key-title">Claude key</h2>
      <Problem error={status.error} retry={status.reload} />
      {key && (
        <p>
          {!key.configured ? 'No key saved.' : key.set_at ? `A key was saved on ${day(key.set_at)}.` : 'A key is saved.'}
          {key.state === 'rejected' && ' Anthropic has since refused it. Save a new one.'}
        </p>
      )}
      <form onSubmit={(e) => void save(e)} method="post">
        {/* No name: a submit without the script would send nothing. */}
        <label>{key?.configured ? 'New Claude API key' : 'Claude API key'} (starts with sk-ant-)
          <input ref={input} type="password" autoComplete="off" spellCheck={false} />
        </label>
        <div className="row">
          <button type="submit" className="primary" disabled={!!busy}>
            {busy === 'save' ? 'Checking and saving…' : key?.configured ? 'Replace key' : 'Save key'}
          </button>
          {key?.configured && !removing && (
            <button ref={removeButton} type="button" disabled={!!busy} onClick={() => setRemoving(true)}>
              {busy === 'remove' ? 'Removing…' : 'Remove key'}
            </button>
          )}
        </div>
      </form>
      {removing && (
        <Confirm question="Remove your Claude key? Searches can’t ask Claude without it." yes="Remove key"
                 no="Keep key" onNo={() => { backToRemove(); setRemoving(false); }} onYes={() => void remove()} />
      )}
      <Said note={note} />
      <p className="muted small">Your key is stored in Google Secret Manager. It can’t be shown again.</p>
    </section>
  );
}

function Preferences() {
  const session = useSession();
  const saved = useLoad('settings', api.settings);
  const [, redraw] = useState(0);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<Note>();
  const draft = session.settingsDraft;
  const reuse = draft.reuse ?? String(saved.data?.reuse_days ?? '');
  const zone = draft.zone ?? saved.data?.time_zone ?? '';
  const own = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const zones = Intl.supportedValuesOf('timeZone');
  const edit = (change: typeof draft) => { Object.assign(draft, change); setNote(undefined); redraw((n) => n + 1); };
  const days = Number(reuse);
  const badDays = note?.good === false && !(Number.isInteger(days) && days >= 1 && days <= 3650);

  async function save(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    if (!(Number.isInteger(days) && days >= 1 && days <= 3650)) {
      setNote({ good: false, text: 'Enter a whole number of days from 1 to 3650.' });
      return;
    }
    setBusy(true);
    setNote(undefined);
    try {
      saved.set(await api.saveSettings({ reuse_days: days, time_zone: zone.trim() }));
      session.settingsDraft = {};
      setNote({ good: true, text: 'Settings saved.' });
    } catch (failure) {
      const unknownZone = failure instanceof ApiError && /time.zone/i.test(failure.message);
      setNote({ good: false, text: unknownZone ? 'That time zone isn’t known. Choose one from the list.' : message(failure) });
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="box" aria-labelledby="pref-title">
      <h2 id="pref-title">Searches</h2>
      <Problem error={saved.error} retry={saved.reload} />
      {!saved.data && !saved.error && <p>Loading…</p>}
      {saved.data && (
        <form onSubmit={(e) => void save(e)} noValidate>
          <label>Reuse a result for this many days (1 to 3650)
            <input type="number" min={1} max={3650} step={1} value={reuse} aria-invalid={badDays}
                   onChange={(e) => edit({ reuse: e.target.value })} />
          </label>
          <label>Time zone, used for dates
            <input type="text" list="zones" autoComplete="off" value={zone} onChange={(e) => edit({ zone: e.target.value })} />
          </label>
          <datalist id="zones">{zones.map((z) => <option key={z} value={z} />)}</datalist>
          {own && own !== zone && (
            <button type="button" className="link" onClick={() => edit({ zone: own })}>Use this computer’s time zone ({own})</button>
          )}
          <div className="row"><button type="submit" className="primary" disabled={busy}>{busy ? 'Saving…' : 'Save settings'}</button></div>
          <Said note={note} />
        </form>
      )}
    </section>
  );
}

export function Settings() {
  const session = useSession();
  useRestoreScroll(true);
  return (
    <>
      <Heading>Settings</Heading>
      <ClaudeKey />
      <Preferences />
      <Blocks />
      <section className="box">
        <h2>Account</h2>
        <p>Signed in as <b>{session.me.name || session.me.email}</b></p>
        <button type="button" onClick={session.signOut}>Sign out</button>
      </section>
    </>
  );
}
