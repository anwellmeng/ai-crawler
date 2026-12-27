import { useEffect, useLayoutEffect, useRef, useState, type FormEvent } from 'react';
import { api, ApiError, awardFileHref, type Award, type AwardEdition, type Awards as Listing,
         type AwardVersion, type RemovedAward } from '../api';
import { lastTry, MAX_AWARDS, reviewable, settle, shortSite, withAward } from '../awards';
import { useJobs, useLoad, useMemoryChanges, useRestoreScroll, useSession } from '../context';
import { go } from '../router';
import { Adding } from './AddAward';
import { openReview, removeAward, restoreAward, REVIEWING, showChanged } from '../start';
import { changeWords, who } from '../sharing';
import { Confirm, Dropped, Heading, Problem, Tag, useFocus } from '../ui';
import { day, EDITION_WORDS, ORIGIN_WORDS, plural, unread } from '../words';

/** The library's list. What has gone from it is dropped, and said. */
export function useAwards() {
  const session = useSession();
  useMemoryChanges();
  const { version } = useJobs();
  const loaded = useLoad('awards', api.awards, `${version}:${session.awards.round}`);
  useLayoutEffect(() => {
    if (loaded.data && settle(session.awards, loaded.data)) session.changed();
  }, [loaded.data, session]);
  return loaded;
}

function choose(session: ReturnType<typeof useSession>, ids: string[]) {
  session.awards.plan = ids;
  session.awards.note = undefined;
  session.awards.dropped = [];
  session.scroll.delete('#/choose');
  go('#/choose');
}

function Edition({ edition }: { edition: AwardEdition }) {
  const { complete, attempt } = edition;
  const last = attempt && attempt.state !== 'complete' ? attempt : null;
  return (
    <li>
      <b>{edition.label}</b>
      {complete && (
        <span> · {plural(complete.sites, 'website')} in this edition{complete.date && `, ${day(complete.date)}`}</span>
      )}
      {!complete && !last && <span className="muted"> · Not collected yet</span>}
      {last && (
        <small>
          Last try: {EDITION_WORDS[last.state].toLowerCase()}
          {!!last.failed_pages && `, ${unread(last.failed_pages)}`}
          {last.state === 'partial' && last.sites !== null && `, ${plural(last.sites, 'website')} in this edition`}
          {last.date && `, ${day(last.date)}`}
          {last.error && `. ${last.error}`}
        </small>
      )}
    </li>
  );
}

function Past({ award }: { award: string }) {
  const { version } = useJobs();
  const loaded = useLoad(`history:${award}`, () => api.awardCollections(award), version);
  const list = loaded.data?.collections;
  return (
    <div className="part">
      <h2>Past collections</h2>
      <Problem error={loaded.error} retry={loaded.reload} />
      {!list && !loaded.error && <p>Loading…</p>}
      {list && !list.length && <p>None yet.</p>}
      {!!list?.length && (
        <ul>
          {list.map((past) => (
            <li key={past.job}>
              <a href={`#/collection/${past.job}`}>{day(past.date)}{past.sample ? ', sample' : ''}</a>
              {' '}· {plural(past.websites, past.sample ? 'link' : 'website')}{past.sample ? '' : ' from this award'}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function Pages({ award, focus }: { award: Award; focus: number }) {
  const session = useSession();
  const memory = session.awards;
  const field = useRef<HTMLTextAreaElement>(null);
  const saving = session.starting.has(`pages:${award.id}`);
  const note = memory.pageNotes.get(award.id);
  const text = memory.pages.get(award.id) ?? '';
  useEffect(() => { if (focus) field.current?.focus(); }, [focus]);

  async function save(event: FormEvent) {
    event.preventDefault();
    const slot = `pages:${award.id}`;
    if (session.starting.has(slot)) return;
    const sent = memory.pages.get(award.id) ?? '';
    if (!sent.trim()) {
      memory.pageNotes.set(award.id, { bad: true, text: 'Paste at least one web address first.' });
      field.current?.focus();
      session.changed();
      return;
    }
    session.starting.add(slot);
    memory.pageNotes.delete(award.id);
    session.changed();
    const keep = (next: Award) => {
      // Their own change, or one they are told about here: not news on the next page.
      memory.shown.delete(next.id);
      const listing = session.data.get('awards') as Listing | undefined;
      if (listing) session.data.set('awards', withAward(listing, next));
    };
    try {
      keep(await api.startPages(award.id, award.version, sent));
      // What was typed since the press stays.
      if (memory.pages.get(award.id) === sent) memory.pages.delete(award.id);
      memory.pageNotes.set(award.id, { bad: false, text: 'Saved. The pages are ready to collect.' });
    } catch (failure) {
      if (!(failure instanceof ApiError)) throw failure;
      const changed = await showChanged(session, failure, [award.id]);
      if (changed?.award) {
        memory.shown.delete(award.id);
        memory.pageNotes.set(award.id, { bad: true,
          text: 'Somebody changed this award since you looked. Your text is still here: check the editions, then press Save again.' });
      } else if (changed) {
        memory.notice = 'Nothing was saved.';
      } else {
        memory.pageNotes.set(award.id, { bad: true, text: failure.message });
      }
    } finally {
      session.starting.delete(slot);
      session.changed();
    }
  }

  const help = `pages-help-${award.id}`;
  const said = `pages-said-${award.id}`;
  return (
    <form onSubmit={(e) => void save(e)} noValidate>
      <label>Winners pages, one web address per line
        <textarea ref={field} rows={3} value={text} spellCheck={false} aria-invalid={!!note?.bad}
                  aria-describedby={note ? `${help} ${said}` : help}
                  onChange={(e) => {
                    memory.pages.set(award.id, e.target.value);
                    memory.pageNotes.delete(award.id);
                    session.changed();
                  }} />
      </label>
      <p className="small" id={help}>Paste a page that lists winners or finalists. Everyone who uses Author Crawler will see these pages.</p>
      {note && <p id={said} className={note.bad ? 'error' : 'done'} role={note.bad ? 'alert' : 'status'}>{note.text}</p>}
      <div className="row"><button type="submit" disabled={saving}>{saving ? 'Saving…' : 'Save'}</button></div>
    </form>
  );
}

function Said({ id }: { id: string }) {
  const { said } = useSession().awards;
  const ref = useFocus<HTMLParagraphElement>(`said:${id}`);
  if (said?.id !== id) return null;
  return <p ref={ref} tabIndex={-1} className={said.bad ? 'error' : 'done'} role={said.bad ? 'alert' : 'status'}>{said.text}</p>;
}

/** A button that asks before it does something for everyone. */
function Asking({ slot, label, name, className = '', busy, question, yes, onYes }: {
  slot: string; label: string; name?: string; className?: string; busy: boolean; question: string; yes: string; onYes: () => void;
}) {
  const session = useSession();
  const memory = session.awards;
  const ref = useFocus<HTMLButtonElement>(slot);
  return (
    <>
      <button ref={ref} type="button" className={className} disabled={busy} aria-label={name}
              onClick={() => { memory.asking = slot; memory.said = undefined; session.changed(); }}>{label}</button>
      {memory.asking === slot && !busy && (
        <Confirm question={question} yes={yes} onYes={onYes}
                 onNo={() => { memory.asking = ''; memory.focus = slot; session.changed(); }} />
      )}
    </>
  );
}

function History({ award }: { award: Award }) {
  const session = useSession();
  const memory = session.awards;
  const loaded = useLoad(`versions:${award.id}:${award.version}`, () => api.awardVersions(award.id), memory.round);
  const found = loaded.data;
  const busy = session.starting.has(`change:${award.id}`);
  const inUse = !!found?.versions.length && !found.versions[0]!.removed;

  const restore = (to: number, name: string) => found && (
    <Asking slot={`restore:${award.id}:${to}`} label="Restore" name={name} busy={busy} yes="Restore"
            question="Restore this version for everyone? The one used now stays in the history."
            onYes={() => void restoreAward(session, award.id, award.name, found.version, to)} />
  );
  const line = (v: AwardVersion) => (
    <li key={v.version}>
      <b>{changeWords(v, !!found?.built_in)}</b> · {who(v)} · {day(v.at)} {v.current && <Tag kind="good">Current</Tag>}
      {!v.removed && v.name !== null && (
        <small>{v.name}{v.editions !== null && ` · ${plural(v.editions, 'edition')}`}</small>
      )}
      {v.usable && !v.current && <div className="row">{restore(v.version, `Restore version ${v.version}`)}</div>}
    </li>
  );

  return (
    <div className="part" id={`history-${award.id}`}>
      <h2>History</h2>
      <Problem error={loaded.error} retry={loaded.reload} />
      {!found && !loaded.error && <p>Loading…</p>}
      {found && !found.versions.length && <p>Nobody has changed this award.</p>}
      {!!found?.versions.length && (
        <ul className="editions">
          {found.versions.map(line)}
          {found.built_in && (
            <li>
              <b>Built-in version</b> {!inUse && <Tag kind="good">Current</Tag>}
              {inUse && <div className="row">{restore(0, 'Restore the built-in version')}</div>}
            </li>
          )}
        </ul>
      )}
    </div>
  );
}

function Sharing({ award }: { award: Award }) {
  const session = useSession();
  const memory = session.awards;
  const history = memory.history.has(award.id);
  const busy = session.starting.has(`change:${award.id}`);
  return (
    <>
      <div className="row">
        <a className="button" href={awardFileHref(award.id)} download>Share award file</a>
        <button type="button" className="link" aria-expanded={history} aria-controls={history ? `history-${award.id}` : undefined}
                onClick={() => {
                  if (history) memory.history.delete(award.id); else memory.history.add(award.id);
                  session.changed();
                }}>History</button>
        {award.origin === 'added' && (
          <Asking slot={`remove:${award.id}`} label="Remove from library" className="link" busy={busy} yes="Remove"
                  question={`Remove ${award.name} for everyone? It can be restored under Removed awards. Websites already collected stay with whoever collected them.`}
                  onYes={() => void removeAward(session, award)} />
        )}
      </div>
      <p className="small">The setup only: no websites, contacts or costs.</p>
      {busy && <p role="status">Saving…</p>}
      <Said id={award.id} />
      {history && <History award={award} />}
    </>
  );
}

function Details({ award, focusPages }: { award: Award; focusPages: number }) {
  const session = useSession();
  const busy = session.starting.has(REVIEWING);
  return (
    <div className="details" id={`details-${award.id}`}>
      <p className="small">
        {award.site} · {ORIGIN_WORDS[award.origin] ?? award.origin}
        {award.verified === 'sample' && ' · Tried on the live site'}
        {award.verified !== 'sample' && award.origin === 'built in' && ' · Not tried on the live site yet'}
      </p>
      {award.built_in_changed && (
        <div className="note caution">The built-in version of this award has changed since it was changed here. This changed one is still used.</div>
      )}
      {award.editions.length > 0 && <ul className="editions">{award.editions.map((e) => <Edition key={e.key} edition={e} />)}</ul>}
      {award.saved && (
        <div className="row">
          <button type="button" disabled={busy} onClick={() => void openReview(session, { job: award.saved!.job, award: award.id })}>
            Review last collection
          </button>
        </div>
      )}
      {award.input && <Pages award={award} focus={focusPages} />}
      <Past award={award.id} />
      <Sharing award={award} />
    </div>
  );
}

function Row({ award, refused }: { award: Award; refused: () => void }) {
  const session = useSession();
  const memory = session.awards;
  const [focusPages, setFocusPages] = useState(0);
  const open = memory.open.has(award.id);
  const toggle = (next: boolean) => {
    if (next) memory.open.add(award.id); else memory.open.delete(award.id);
    setFocusPages(0);
    session.changed();
  };
  const select = (on: boolean) => {
    memory.notice = '';
    memory.note = undefined;
    memory.dropped = [];
    if (on && memory.selected.size >= MAX_AWARDS) refused();
    else if (on) memory.selected.add(award.id);
    else memory.selected.delete(award.id);
    session.changed();
  };
  const why = `why-${award.id}`;
  const tried = lastTry(award);
  return (
    <li className="award">
      <div className="item">
        <label className="option grow">
          <input type="checkbox" checked={memory.selected.has(award.id)} disabled={award.needs_start_pages}
                 aria-describedby={award.needs_start_pages ? why : undefined} onChange={(e) => select(e.target.checked)} />
          <span><b>{award.name}</b><small>{shortSite(award.site)}</small></span>
        </label>
        <div className="status">
          {award.needs_start_pages ? (
            <><Tag kind="caution">Needs a winners page</Tag><small id={why}>Add one before it can be selected.</small></>
          ) : award.saved ? (
            <><b>{plural(award.saved.sites, 'website')}</b><small>Last saved collection, {day(award.saved.date)}</small></>
          ) : tried ? (
            <Tag kind="caution">{tried === 'failed' ? 'Last try found no websites' : 'Last try was stopped'}</Tag>
          ) : <Tag kind="good">Ready to collect</Tag>}
        </div>
        <div className="row">
          {award.needs_start_pages ? (
            <button type="button" aria-label={`Set up ${award.name}`}
                    onClick={() => { memory.open.add(award.id); setFocusPages((n) => n + 1); session.changed(); }}>Set up…</button>
          ) : (
            <button type="button" aria-label={`Collect ${award.name}`} onClick={() => choose(session, [award.id])}>Collect…</button>
          )}
          <button type="button" className="link" aria-expanded={open} aria-controls={open ? `details-${award.id}` : undefined}
                  aria-label={`Details of ${award.name}`} onClick={() => toggle(!open)}>Details</button>
        </div>
      </div>
      {open && <Details award={award} focusPages={focusPages} />}
    </li>
  );
}

function RemovedRow({ entry }: { entry: RemovedAward }) {
  const session = useSession();
  const memory = session.awards;
  const busy = session.starting.has(`change:${entry.id}`);
  const past = memory.removedPast.has(entry.id);
  return (
    <li>
      <div className="item">
        <div className="grow">
          <b>{entry.name}</b>
          <small>{shortSite(entry.site)}</small>
          <small>Removed by {who(entry)}, {day(entry.at)}</small>
        </div>
        <div className="row">
          <button type="button" disabled={busy} aria-label={`Restore ${entry.name}`}
                  onClick={() => void restoreAward(session, entry.id, entry.name, entry.version, entry.restore, true)}>
            {busy ? 'Restoring…' : 'Restore'}
          </button>
          <button type="button" className="link" aria-expanded={past} aria-label={`Past collections of ${entry.name}`}
                  onClick={() => {
                    if (past) memory.removedPast.delete(entry.id); else memory.removedPast.add(entry.id);
                    session.changed();
                  }}>Past collections</button>
        </div>
      </div>
      <Said id={entry.id} />
      {past && <Past award={entry.id} />}
    </li>
  );
}

function Removed({ entries }: { entries: RemovedAward[] }) {
  const session = useSession();
  const memory = session.awards;
  if (!entries.length) return null;
  return (
    <details className="box removed" open={memory.removedOpen}
             onToggle={(event) => {
               if (event.currentTarget.open === memory.removedOpen) return;
               memory.removedOpen = event.currentTarget.open;
               session.changed();
             }}>
      <summary>Removed awards ({entries.length})</summary>
      <ul>{entries.map((entry) => <RemovedRow key={entry.id} entry={entry} />)}</ul>
    </details>
  );
}

function Notice() {
  const { notice } = useSession().awards;
  const ref = useFocus<HTMLDivElement>('notice');
  return notice ? <div ref={ref} tabIndex={-1} className="note" role="status">{notice}</div> : null;
}

export function Awards() {
  const session = useSession();
  const memory = session.awards;
  const loaded = useAwards();
  const awards = loaded.data?.awards ?? [];
  const problems = loaded.data?.problems ?? [];
  const selected = awards.filter((a) => memory.selected.has(a.id) && !a.needs_start_pages);
  const reviewing = session.starting.has(REVIEWING);
  const note = memory.note?.at === location.hash ? memory.note : undefined;
  useRestoreScroll(!!loaded.data);

  const say = (text: string) => { memory.note = { at: location.hash, text }; session.changed(); };
  const review = () => {
    if (!selected.length) return say('Tick at least one award.');
    const none = selected.filter((a) => !reviewable(a));
    memory.dropped = [];
    if (none.length) return say(`Nothing has been collected yet for ${none.map((a) => a.name).join(', ')}. Collect it first, or untick it.`);
    void openReview(session, { awards: selected.map((a) => ({ id: a.id, editions: null })) });
  };

  return (
    <>
      <div className="titled">
        <Heading note="Collect author websites for free. You review them before anything is sent to Claude.">Award library</Heading>
        <div className="row">
          <button type="button" onClick={() => go('#/import')}>Import award</button>
          <button type="button" className="primary" onClick={() => go('#/add')}>Add award</button>
        </div>
      </div>
      <Notice />
      <Dropped />
      <Adding />
      <Problem error={loaded.error} retry={loaded.reload} />
      {!loaded.data && !loaded.error && <p>Loading…</p>}
      {loaded.data && (
        <>
          <div className="box list library">
            <div className="tools">
              <strong className="grow" role="status">
                {selected.length ? `${selected.length} selected` : 'Select awards to combine them'}
              </strong>
              {selected.length > 0 && (
                <button type="button" className="link"
                        onClick={() => { memory.selected.clear(); memory.note = undefined; memory.dropped = []; session.changed(); }}>Clear</button>
              )}
              <button type="button" disabled={reviewing} onClick={review}>{reviewing ? 'Preparing…' : 'Review saved websites'}</button>
              <button type="button" className="primary"
                      onClick={() => (selected.length ? choose(session, selected.map((a) => a.id)) : say('Tick at least one award.'))}>
                Choose editions…
              </button>
              {note && <p className="error" role="alert">{note.text}</p>}
            </div>
            <ul>
              {awards.map((award) => (
                <Row key={award.id} award={award} refused={() => say(`At most ${MAX_AWARDS} awards at once.`)} />
              ))}
            </ul>
          </div>
          <p className="small">“Review saved websites” reviews links you collected earlier, without visiting the award again.</p>
          <Removed entries={loaded.data.removed ?? []} />
          {problems.length > 0 && (
            <div className="note">
              <span>
                {plural(problems.length, 'award')} can’t be read: {problems.map((p) => `${p.id}. ${p.message}`).join(' ')}
              </span>
            </div>
          )}
        </>
      )}
    </>
  );
}
