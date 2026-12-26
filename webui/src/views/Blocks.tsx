import { useEffect, useRef, type FormEvent } from 'react';
import { api, ApiError, type BlocksPreview } from '../api';
import {
  addedWords, addLabel, blockQuestion, countWords, domainsIn, hide, hints, MAX_LIST_BYTES, MAX_REMOVE,
  MAX_TEXT, PAGE, previewWords, removedWords, removeQuestion, selectedWords, selection, take, type Note,
} from '../blocks';
import { useMemoryChanges, useSession, type Session } from '../context';
import { who } from '../sharing';
import { Confirm, Problem } from '../ui';
import { day, number, plural } from '../words';

/** The list again, partly hidden unless the entries are open. */
async function load(session: Session): Promise<void> {
  const memory = session.blocks;
  const round = ++memory.round;
  try {
    const list = await api.blocks(memory.open);
    if (round === memory.round) take(memory, list);
  } catch (failure) {
    if (!(failure instanceof ApiError)) throw failure;
    if (round === memory.round) memory.loadError = failure.message;
  }
  session.changed();
}

/** Results seen before may show someone who is blocked now. */
function forgetResults(session: Session): void {
  for (const key of [...session.data.keys()]) if (key.startsWith('results:')) session.data.delete(key);
}

/** After no reply the change may have happened all the same. */
function lost(session: Session, failure: ApiError, what: string): Note {
  if (!failure.lost) return { good: false, lines: [failure.message] };
  forgetResults(session);
  void load(session);
  return { good: false, lines: [`It isn’t known whether they were ${what}. ${failure.message}`] };
}

async function show(session: Session): Promise<void> {
  const memory = session.blocks;
  if (memory.busy) return;
  const { visit } = memory;
  Object.assign(memory, { busy: 'show', loadError: '' });
  session.changed();
  try {
    const list = await api.blocks(true);
    if (visit !== memory.visit) return;
    memory.open = true;
    take(memory, list);
  } catch (failure) {
    if (!(failure instanceof ApiError)) throw failure;
    if (visit === memory.visit) memory.loadError = failure.message;
  }
  memory.busy = '';
  session.changed();
}

async function add(session: Session): Promise<void> {
  const memory = session.blocks;
  if (memory.busy) return;
  Object.assign(memory, { busy: 'add', asking: '', addNote: undefined });
  session.changed();
  try {
    const reply = await api.addBlocks(memory.text);
    take(memory, reply.list);
    forgetResults(session);
    memory.text = '';
    memory.addNote = { good: true, lines: [addedWords(reply.added.length, reply.already)] };
  } catch (failure) {
    if (!(failure instanceof ApiError)) throw failure;
    memory.addNote = lost(session, failure, 'added');
  } finally {
    memory.busy = '';
    session.changed();
  }
}

async function remove(session: Session): Promise<void> {
  const memory = session.blocks;
  if (memory.busy || !memory.list) return;
  const { selected } = selection(memory.list, memory.query, memory.ticks);
  if (!selected.length) return;
  const { visit } = memory;
  Object.assign(memory, { busy: 'remove', asking: '', removeNote: undefined });
  session.changed();
  try {
    const reply = await api.removeBlocks(selected);
    take(memory, reply.list);
    forgetResults(session);
    // The lines name addresses: not after the entries were hidden.
    if (visit === memory.visit) {
      memory.ticks = new Set();
      memory.removeNote = { good: true, lines: removedWords(reply.removed.length, reply.covered, reply.list) };
    }
  } catch (failure) {
    if (!(failure instanceof ApiError)) throw failure;
    memory.removeNote = lost(session, failure, 'removed');
  } finally {
    memory.busy = '';
    session.changed();
  }
}

/** Ask what the file would add. Nothing is written. `again` after a lost reply to adding it. */
async function check(session: Session, file: File, again = false): Promise<void> {
  const memory = session.blocks;
  const from = location.hash;
  // Only while the person is still here: not on a later visit.
  const point = (at: 'preview' | 'file') => (location.hash === from ? at : '');
  Object.assign(memory, { file, preview: undefined, reading: file.name, importError: '', importAlert: '', importNote: '' });
  session.changed();
  const unsure = 'It isn’t known whether they were added';
  try {
    memory.preview = await api.previewBlocks(file);
    if (again) memory.importAlert = `${unsure}, so the file was checked again.`;
    memory.focus = point('preview');
  } catch (failure) {
    if (!(failure instanceof ApiError)) throw failure;
    memory.importError = again ? `${unsure}. ${failure.message}` : failure.message;
    // Kept after a lost reply, so that it can be checked again.
    if (!again && !failure.lost) memory.file = undefined;
  } finally {
    memory.reading = '';
    session.changed();
  }
}

function choose(session: Session, file: File | undefined): void {
  const memory = session.blocks;
  if (!file || memory.reading || memory.busy === 'import') return;
  if (file.size > MAX_LIST_BYTES) {
    Object.assign(memory, { file: undefined, preview: undefined, importNote: '', importError: 'That file is larger than 5 MB.' });
    session.changed();
    return;
  }
  void check(session, file);
}

async function addFile(session: Session): Promise<void> {
  const memory = session.blocks;
  const { file, preview } = memory;
  if (memory.busy || !file || !preview) return;
  const from = location.hash;
  const point = (at: 'preview' | 'file') => (location.hash === from ? at : '');
  Object.assign(memory, { busy: 'import', importError: '', importAlert: '' });
  session.changed();
  try {
    const reply = await api.importBlocks(file, preview.stamp);
    take(memory, reply.list);
    forgetResults(session);
    Object.assign(memory, { file: undefined, preview: undefined, importNote: addedWords(reply.added, 0), focus: point('file') });
  } catch (failure) {
    if (!(failure instanceof ApiError)) throw failure;
    const now = (failure.data as { preview?: BlocksPreview } | null)?.preview;
    if (failure.status === 409 && now) {
      Object.assign(memory, { preview: now, importAlert: failure.message, focus: point('preview') });
    } else if (failure.lost) {
      forgetResults(session);
      void load(session);
      await check(session, file, true);
    } else {
      memory.importError = failure.message;
    }
  } finally {
    memory.busy = '';
    session.changed();
  }
}

function Said({ note }: { note: Note | undefined }) {
  if (!note) return null;
  return (
    <div role={note.good ? 'status' : 'alert'}>
      {note.lines.map((line) => <p key={line} className={note.good ? 'done' : 'error'}>{line}</p>)}
    </div>
  );
}

function Add() {
  const session = useSession();
  const memory = session.blocks;
  const { text, asking, busy } = memory;
  const button = useRef<HTMLButtonElement>(null);

  function submit(event: FormEvent) {
    event.preventDefault();
    if (memory.busy) return;
    const refuse = !memory.text.trim() ? 'Type an email address or @domain.com first.'
      : memory.text.length > MAX_TEXT ? 'That is too much at once. Add less, or import a file.' : '';
    if (refuse) {
      memory.addNote = { good: false, lines: [refuse] };
      session.changed();
    } else if (domainsIn(memory.text).length) {
      Object.assign(memory, { asking: 'add', addNote: undefined });
      session.changed();
    } else {
      void add(session);
    }
  }

  return (
    <form onSubmit={submit} noValidate>
      <label>Email addresses or @domains, separated by spaces, commas or new lines
        <textarea rows={3} spellCheck={false} autoCapitalize="none" autoComplete="off" value={text}
                  readOnly={busy === 'add'} onChange={(e) => {
                    Object.assign(memory, { text: e.target.value, addNote: undefined, asking: asking === 'add' ? '' : asking });
                    session.changed();
                  }} />
      </label>
      <p className="muted small">@example.com blocks everyone at example.com, for all of you.</p>
      <div className="row">
        {/* Not disabled while adding: it keeps the focus. */}
        <button ref={button} type="submit" className="primary" aria-busy={busy === 'add'}
                disabled={!!busy && busy !== 'add'}>
          {busy === 'add' ? 'Adding…' : 'Add to list'}
        </button>
      </div>
      {asking === 'add' && (
        <Confirm question={blockQuestion(domainsIn(text))} yes="Yes, block"
                 onNo={() => { button.current?.focus(); memory.asking = ''; session.changed(); }}
                 onYes={() => { button.current?.focus(); void add(session); }} />
      )}
      <Said note={memory.addNote} />
    </form>
  );
}

function ImportList() {
  const session = useSession();
  const memory = session.blocks;
  const { file, preview, reading, busy, importError, importAlert, importNote } = memory;
  const input = useRef<HTMLInputElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    const target = memory.focus === 'preview' ? heading.current : memory.focus === 'file' ? input.current : null;
    if (!target || target === input.current && (reading || busy === 'import')) return;
    memory.focus = '';
    target.focus();
  });
  const saving = busy === 'import';
  const found = preview ? preview.addresses + preview.domains : 0;
  const cancel = () => {
    Object.assign(memory, { file: undefined, preview: undefined, importAlert: '', importError: '', focus: 'file' });
    session.changed();
  };

  return (
    <div>
      <label className="button file">
        Import a list…
        <input ref={input} type="file" accept=".csv,.txt,.xlsx" disabled={!!reading || saving}
               onChange={(e) => { choose(session, e.target.files?.[0]); e.target.value = ''; }} />
      </label>
      <p className="muted small">
        A .csv, .txt or .xlsx file. Every email address and @domain in the file is added, whatever column it is in.
        You can look before anything is added.
      </p>
      {reading && <p role="status">Reading {reading}…</p>}
      {importError && <div className="note bad" role="alert">{importError}</div>}
      {importError && file && !preview && !reading && (
        <button type="button" onClick={() => void check(session, file)}>Check {file.name} again</button>
      )}
      {preview && (
        <div className="box" role="group" aria-label="What the file holds">
          {importAlert && <div className="note caution" role="alert">{importAlert}</div>}
          <h3 ref={heading} tabIndex={-1}>{previewWords(preview)}</h3>
          {found > 0 && preview.examples.length > 0 && (
            <div>
              <p>For example:</p>
              <ul>{preview.examples.map((entry) => <li key={entry}>{entry}</li>)}</ul>
            </div>
          )}
          {preview.shared.length > 0 && <p>Left out, because many people share them: {preview.shared.join(', ')}.</p>}
          <div className="row">
            {found > 0 && (
              <button type="button" className="primary" aria-busy={saving} disabled={!!busy && !saving}
                      onClick={() => void addFile(session)}>
                {saving ? 'Adding…' : addLabel(preview)}
              </button>
            )}
            <button type="button" disabled={saving} onClick={cancel}>{found > 0 ? 'Cancel' : 'Close'}</button>
          </div>
        </div>
      )}
      {importNote && <p className="done" role="status">{importNote}</p>}
    </div>
  );
}

function Entries() {
  const session = useSession();
  const memory = session.blocks;
  const { list, open, query, ticks, shown, busy, asking } = memory;
  const toggle = useRef<HTMLButtonElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const emptied = open && !list?.entries.length;
  // The button that was pressed has gone with the last entry.
  useEffect(() => { if (emptied && document.activeElement === document.body) toggle.current?.focus(); }, [emptied]);
  if (!list || (!open && !list.entries.length)) return <Said note={memory.removeNote} />;
  const { matching, selected, hiddenSelected } = selection(list, query, ticks);
  const all = matching.length > 0 && matching.every((e) => ticks.has(e.entry));
  const change = (next: Partial<typeof memory>) => { Object.assign(memory, next); session.changed(); };

  return (
    <div>
      <button ref={toggle} type="button" aria-expanded={open} aria-busy={busy === 'show'}
              onClick={() => {
                if (!open) { void show(session); return; }
                hide(memory);
                session.changed();
              }}>
        {open ? 'Hide entries' : busy === 'show' ? 'Loading…' : 'Show entries'}
      </button>
      {!open && <p className="muted small">On the list, partly hidden: {hints(list).join(', ')}{list.entries.length > 5 ? ', …' : ''}</p>}
      {open && list.entries.length > 0 && (
        <>
          <label>Search the list
            <input type="search" value={query} onChange={(e) => change({ query: e.target.value, shown: PAGE })} />
          </label>
          <label className="option">
            <input type="checkbox" checked={all} disabled={!matching.length} onChange={() => {
              const next = new Set(ticks);
              for (const e of matching) { if (all) next.delete(e.entry); else next.add(e.entry); }
              change({ ticks: next, removeNote: undefined });
            }} />
            Select all ({number(matching.length)})
          </label>
          {!matching.length && <p>Nothing matches the search.</p>}
          {matching.length > 0 && (
            <ul className="entries">
              {matching.slice(0, shown).map((e) => (
                <li key={e.entry}>
                  <label className="option">
                    <input type="checkbox" checked={ticks.has(e.entry)} onChange={(event) => {
                      const next = new Set(ticks);
                      if (event.target.checked) next.add(e.entry); else next.delete(e.entry);
                      change({ ticks: next, removeNote: undefined });
                    }} />
                    <span><b>{e.entry}</b><small>Added by {who(e)}, {day(e.at)}</small></span>
                  </label>
                </li>
              ))}
            </ul>
          )}
          {matching.length > shown && (
            <div className="row">
              <button type="button" onClick={() => change({ shown: shown + PAGE })}>Show more</button>
              <span className="small">Showing {number(shown)} of {number(matching.length)}</span>
            </div>
          )}
          <div className="row">
            <button ref={button} type="button" aria-busy={busy === 'remove'}
                    aria-disabled={!selected.length || (!!busy && busy !== 'remove')}
                    onClick={() => {
                      if (busy || !selected.length) return;
                      if (selected.length > MAX_REMOVE) {
                        change({ removeNote: { good: false, lines: [`Remove at most ${number(MAX_REMOVE)} at a time.`] } });
                      } else change({ asking: 'remove', removeNote: undefined });
                    }}>
              {busy === 'remove' ? 'Removing…' : `Remove selected (${number(selected.length)})…`}
            </button>
            <span className="small" role="status">{selected.length ? selectedWords(selected.length, hiddenSelected) : ''}</span>
          </div>
          {asking === 'remove' && selected.length > 0 && (
            <Confirm question={removeQuestion(selected.length)} yes="Remove"
                     onNo={() => { button.current?.focus(); change({ asking: '' }); }}
                     onYes={() => { button.current?.focus(); void remove(session); }} />
          )}
        </>
      )}
      <Said note={memory.removeNote} />
    </div>
  );
}

function Changes() {
  const session = useSession();
  const memory = session.blocks;
  const history = memory.list?.history ?? [];
  if (!history.length) return null;
  return (
    <details open={memory.changesOpen} onToggle={(event) => {
      const next = event.currentTarget.open;
      if (next === memory.changesOpen) return;
      memory.changesOpen = next;
      session.changed();
    }}>
      <summary>Changes</summary>
      <ul>
        {history.map((item, i) => {
          const name = who(item);
          const more = item.count - item.entries.length;
          return (
            <li key={i}>
              <p><b>{name.charAt(0).toUpperCase() + name.slice(1)} {item.change} {plural(item.count, 'entry', 'entries')}</b>, {day(item.at)}</p>
              <p className="small">{item.entries.join(', ')}{more > 0 ? ` and ${number(more)} more` : ''}</p>
            </li>
          );
        })}
      </ul>
    </details>
  );
}

export function Blocks() {
  const session = useSession();
  useMemoryChanges();
  const { list, loadError } = session.blocks;
  useEffect(() => {
    void load(session);
    // Leaving Settings hides the entries again.
    return () => hide(session.blocks);
  }, [session]);

  return (
    <section className="box blocks" aria-labelledby="blocks-title">
      <h2 id="blocks-title">Do-not-email list</h2>
      <p>Shared by all of you. Nobody on it is included in anyone’s mailing list.</p>
      <Problem error={loadError || undefined} retry={() => void load(session)} />
      {!list && !loadError && <p>Loading…</p>}
      {list && <p><b>{countWords(list)}</b></p>}
      <Add />
      <ImportList />
      <Entries />
      <Changes />
    </section>
  );
}
