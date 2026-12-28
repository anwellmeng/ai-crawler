// One award being added: reading, a question, the sample, or why it stopped.
// Everything from the site is shown as text; none of its addresses is a link.
import { useEffect, useRef, useState, type FormEvent } from 'react';
import { api, ApiError, type Discovery as View, type DiscoverJob, type DiscoveryResult, type Question } from '../api';
import {
  answerBody, answersFor, keyFor, labelsOf, nothingFound, reconcile, stillNeeded, unanswered, whyNotSave,
  type Corrections,
} from '../adding';
import { useJobs, useLoad, useMemoryChanges, useRestoreScroll, useSession, type Session } from '../context';
import { go } from '../router';
import { BackToLibrary, Bar, Confirm, Heading, Problem, Tag, useReturnFocus } from '../ui';
import { describeJob, DISCOVERY_WORDS, ended, NOTHING_WORDS, plural } from '../words';

const slotOf = (id: string) => `discovery:${id}`;

function say(session: Session, view: View, text: string) {
  session.adding.notes.set(view.id, { revision: view.revision, text });
  session.changed();
}

function leave(session: Session, id: string, from: string, notice: string) {
  const memory = session.adding;
  memory.corrections.delete(id);
  memory.notes.delete(id);
  for (const slot of [...memory.answers.keys()]) if (slot.startsWith(`${id}:`)) memory.answers.delete(slot);
  session.data.delete(slotOf(id));
  session.data.delete('discoveries');
  session.scroll.delete('#/awards');
  session.jobs.forget(id);
  session.awards.notice = notice;
  if (session.tabs.awards === from) session.tabs.awards = '#/awards';
  if (location.hash === from) go('#/awards');
}

/** One thing asked of the service about this award, never two at once. */
async function act(session: Session, view: View, name: string, work: () => Promise<void>): Promise<void> {
  const slot = slotOf(view.id);
  if (session.starting.has(slot)) return;
  session.starting.add(slot);
  session.adding.notes.delete(view.id);
  if (name) session.jobs.addPending(view.id, view.name);
  session.changed();
  try {
    await work();
  } catch (failure) {
    if (!(failure instanceof ApiError)) throw failure;
    if (name && !failure.lost) session.adding.keys.delete(`${name}:${view.id}`);
    const now = (failure.data as { discovery?: View } | null)?.discovery;
    if (failure.status === 409 && now) {
      session.data.set(slot, now);
      if (now.job) session.jobs.adopt(now.job);
      say(session, now, `${failure.message.replace(/\.$/, '')}. Nothing was sent. This is where it stands now.`);
    } else {
      say(session, view, failure.message);
      // What happened isn't known, or it is gone: ask.
      if (failure.lost || failure.status === 404 || failure.status === 409) session.jobs.poke();
      if (failure.status === 404 || failure.status === 409) void api.discovery(view.id).then(
        (found) => { session.data.set(slot, found); session.changed(); },
        (error: unknown) => {
          if (!(error instanceof ApiError) || error.status !== 404) return;
          session.data.delete(slot);
          session.data.delete('discoveries');
          session.jobs.forget(view.id);
          session.changed();
        });
    }
  } finally {
    if (name) session.jobs.removePending(view.id);
    session.starting.delete(slot);
    session.changed();
  }
}

/** The reply to something that started a job. */
function started(session: Session, name: string, next: View, doing?: 'answer' | 'check') {
  session.adding.keys.delete(`${name}:${next.id}`);
  session.data.set(slotOf(next.id), next);
  session.data.delete('discoveries');
  if (next.job && doing) session.adding.doing.set(next.job.id, doing);
  session.jobs.removePending(next.id);
  if (next.job) session.jobs.adopt(next.job);
}

function Note({ view }: { view: View }) {
  const note = useSession().adding.notes.get(view.id);
  return note?.revision === view.revision ? <div className="note bad" role="alert">{note.text}</div> : null;
}

function Discard({ view, label = 'Discard' }: { view: View; label?: string }) {
  const session = useSession();
  const [asking, setAsking] = useState(false);
  const [opener, backToOpener] = useReturnFocus<HTMLButtonElement>(asking);
  const discard = () => {
    setAsking(false);
    const from = location.hash;
    void act(session, view, '', async () => {
      try {
        await api.discardDiscovery(view.id);
      } catch (failure) {
        if (!(failure instanceof ApiError) || failure.status !== 404) throw failure;
      }
      leave(session, view.id, from, `${view.name} was discarded.`);
    });
  };
  if (!asking) {
    return <button ref={opener} type="button" className="link" disabled={session.starting.has(slotOf(view.id))} onClick={() => setAsking(true)}>{label}</button>;
  }
  return (
    <Confirm question={`Discard ${view.name}? Its pages, answers and sample are deleted.`} yes="Yes, discard"
             onNo={() => { backToOpener(); setAsking(false); }} onYes={discard} />
  );
}

function ReadAgain({ view }: { view: View }) {
  const session = useSession();
  const busy = session.starting.has(slotOf(view.id));
  const again = () => void act(session, view, 'again', async () => {
    started(session, 'again', await api.readAgain(view.id, keyFor(session.adding, `again:${view.id}`, view.job?.id ?? view.revision)));
  });
  return <button type="button" className="primary" aria-busy={busy} onClick={again}>{busy ? 'Starting…' : 'Try again'}</button>;
}

function Working({ view, job }: { view: View; job: DiscoverJob | null }) {
  const session = useSession();
  const state = useJobs();
  const words = job && !ended(job) ? describeJob(job, state.stopping.includes(job.id), session.adding.doing.get(job.id)) : null;
  return (
    <div className="box">
      <p><b>{view.name}</b>{words?.detail && ` · ${words.detail}`}</p>
      {words?.bar && <Bar value={words.bar} label={words.headline} />}
      <p>You can close this page or your computer. It carries on.</p>
      <p>No Claude charge. Nothing is shared until you approve it.</p>
      <Problem error={job ? state.errors[view.id] : undefined} />
      <Note view={view} />
      {job && words && (
        <div className="row actions">
          <button type="button" disabled={words.stopping || !words.canStop} onClick={() => void session.jobs.stop(job)}>Stop</button>
        </div>
      )}
    </div>
  );
}

function Ask({ view, question }: { view: View; question: Question }) {
  const session = useSession();
  const memory = session.adding;
  const answers = answersFor(memory, view.id, question.id);
  const form = useRef<HTMLFormElement>(null);
  const busy = session.starting.has(slotOf(view.id));
  const missing = unanswered(question, answers);
  const groups = question.kind === 'extract'
    ? question.pages.map((p) => ({ group: p.page, page: p.page, title: p.title,
        links: p.links.map((l) => ({ url: l.url, words: [l.text, l.label].filter(Boolean).join(' · '), context: l.context })) }))
    : [{ group: '', page: question.page, title: question.title,
        links: question.links.map((l) => ({ url: l.url, words: l.text,
          context: l.in_chrome_region ? 'In the page’s menu or footer' : '' })) }];
  const flagged = answers.attempted ? missing : [];

  const pick = (group: string, index: number) => {
    answers.picks.set(group, index);
    memory.notes.delete(view.id);
    session.changed();
  };

  function send(event: FormEvent) {
    event.preventDefault();
    if (session.starting.has(slotOf(view.id))) return;
    const body = answerBody(question, answers);
    if (!body) {
      answers.attempted = true;
      session.changed();
      const first = unanswered(question, answers)[0];
      const fieldset = form.current?.querySelectorAll('fieldset')[groups.findIndex((g) => g.group === first)];
      fieldset?.scrollIntoView({ block: 'start' });
      fieldset?.querySelector('input')?.focus({ preventScroll: true });
      return;
    }
    void act(session, view, 'answer', async () => {
      started(session, 'answer', await api.answer(view.id, body, keyFor(memory, `answer:${view.id}`, body)), 'answer');
    });
  }

  return (
    <form ref={form} className="asking" onSubmit={send} noValidate>
      <p><b>{view.name}</b></p>
      <p>{question.text}</p>
      {groups.map(({ group, page, title, links }, n) => {
        const bad = flagged.includes(group);
        const error = `missing-${n}`;
        return (
          <fieldset key={`${question.id}:${group}`} className={bad ? 'invalid' : ''} disabled={busy}
                    aria-describedby={bad ? error : undefined}>
            <legend>{groups.length > 1 && `${n + 1}. `}{title || 'Page without a title'}</legend>
            <p className="small">{page}</p>
            {bad && <p className="error" id={error}>Choose one answer for this page</p>}
            <div>
              {links.map((link, i) => (
                <label className="option" key={i}>
                  <input type="radio" name={`${question.id}-${n}`} checked={answers.picks.get(group) === i}
                         onChange={() => pick(group, i)} />
                  <span>
                    {link.url}
                    {link.words && <small>{link.words}</small>}
                    {link.context && <small className="muted">{link.context}</small>}
                  </span>
                </label>
              ))}
              <label className="option">
                <input type="radio" name={`${question.id}-${n}`} checked={answers.picks.get(group) === -1}
                       onChange={() => pick(group, -1)} />
                <span>None of these</span>
              </label>
            </div>
          </fieldset>
        );
      })}
      <div className="box footer">
        <Note view={view} />
        {flagged.length > 0 && <p className="error" role="alert">{stillNeeded(flagged.length)}</p>}
        <p className="small">The next step takes one to two minutes to start.</p>
        <div className="row">
          <strong className="grow" role="status">{groups.length - missing.length} of {groups.length} answered</strong>
          <Discard view={view} />
          <button type="submit" className="primary" aria-busy={busy}>{busy ? 'Sending…' : 'Use these answers'}</button>
        </div>
      </div>
    </form>
  );
}

const CHANGE_WORDS = { new: 'New', changed: 'Changed', removed: 'Removed', unchanged: '' } as const;

function Choices({ entry, corrections, busy, change }: {
  entry: DiscoveryResult['pages'][number]; corrections: Corrections; busy: boolean;
  change: (value: string | null | Set<string> | undefined) => void;
}) {
  const value = corrections.values.get(entry.page);
  if (value instanceof Set) return null;
  const chosen = value === undefined ? entry.current : value;
  const set = (next: string | null) => change(next === entry.current ? undefined : next);
  return (
    <fieldset className="choice" disabled={busy}>
      <legend className="sr-only">The author’s website on {entry.title || entry.page}</legend>
      {[...entry.links.map((l) => ({ url: l.url as string | null, link: l })), { url: null, link: null }].map(({ url, link }, i) => (
        <label className="option" key={i}>
          <input type="radio" name={`correct-${entry.page}`} checked={chosen === url} onChange={() => set(url)} />
          <span>
            {link ? link.url : 'None of these'}
            {url === entry.current && <> <Tag>Current</Tag></>}
            {link && (link.text || link.label) && <small>{[link.text, link.label].filter(Boolean).join(' · ')}</small>}
            {link?.context && <small className="muted">{link.context}</small>}
          </span>
        </label>
      ))}
    </fieldset>
  );
}

function Ticks({ entry, corrections, busy, change }: {
  entry: DiscoveryResult['pages'][number]; corrections: Corrections; busy: boolean;
  change: (value: Set<string> | undefined) => void;
}) {
  const value = corrections.values.get(entry.page);
  const rejected = value instanceof Set ? value : new Set<string>();
  return (
    <fieldset className="choice" disabled={busy}>
      <legend className="sr-only">Which links on {entry.title || entry.page} are authors’ websites</legend>
      <p className="small">Untick a link that is not an author’s website.</p>
      {entry.links.map((link, i) => (
        <label className="option" key={i}>
          <input type="checkbox" checked={!rejected.has(link.url)} onChange={(e) => {
            const next = new Set(rejected);
            if (e.target.checked) next.delete(link.url); else next.add(link.url);
            change(next.size ? next : undefined);
          }} />
          <span>{link.url}{(link.text || link.label) && <small>{[link.text, link.label].filter(Boolean).join(' · ')}</small>}</span>
        </label>
      ))}
    </fieldset>
  );
}

function Pages({ view, result, corrections, busy }: {
  view: View; result: DiscoveryResult; corrections: Corrections; busy: boolean;
}) {
  const session = useSession();
  const memory = session.adding;
  const many = result.per_page === 'many';
  const conflicts = [...result.conflicts, ...(view.check?.conflicts ?? [])];
  const pages = [...new Set([
    ...result.sample.rows.map((r) => r.page), ...result.pages.map((p) => p.page),
    ...result.changes.filter((c) => c.status !== 'unchanged').map((c) => c.page), ...conflicts.map((c) => c.page),
  ])];
  if (!pages.length) return null;
  return (
    <ul className="box list found">
      {pages.map((page) => {
        const entry = result.pages.find((p) => p.page === page);
        const websites = result.sample.rows.filter((r) => r.page === page).map((r) => r.website);
        const value = corrections.values.get(page);
        const slot = `${view.id}:${page}`;
        const open = memory.open.has(slot);
        const change = (next: string | null | Set<string> | undefined) => {
          if (next === undefined) corrections.values.delete(page); else corrections.values.set(page, next);
          corrections.note = '';
          memory.notes.delete(view.id);
          session.changed();
        };
        const title = entry?.title || page;
        return (
          <li key={page}>
            <div className="item">
              <div className="grow">
                <b>{title}</b>
                {title !== page && <small>{page}</small>}
                {value !== undefined && !(value instanceof Set) ? (
                  <p>Your choice: <b>{value ?? 'None of these'}</b></p>
                ) : websites.length ? (
                  <ul className="taken">{websites.map((w, i) => (
                    <li key={i}>→ {w}{value instanceof Set && value.has(w) && <> <Tag kind="caution">Not an author</Tag></>}</li>
                  ))}</ul>
                ) : <p className="muted">No link taken</p>}
              </div>
              <div className="row">
                {value !== undefined && <Tag kind="caution">Not checked yet</Tag>}
                {result.changes.filter((c) => c.page === page && c.status !== 'unchanged').map((c, i) => (
                  <Tag key={i}>
                    {CHANGE_WORDS[c.status]}{c.status === 'changed' && c.old && ` from ${c.old}`}
                    {c.status === 'removed' && c.old && `: ${c.old}`}{c.status === 'new' && many && c.new && `: ${c.new}`}
                  </Tag>
                ))}
                {entry && entry.links.length > 0 && (
                  <button type="button" aria-expanded={open} aria-label={`Correct ${title}`}
                          onClick={() => { if (open) memory.open.delete(slot); else memory.open.add(slot); session.changed(); }}>
                    Correct
                  </button>
                )}
              </div>
            </div>
            {conflicts.filter((c) => c.page === page).map((c, i) => <p className="error" key={i}>{c.problem}</p>)}
            {open && entry && (many
              ? <Ticks entry={entry} corrections={corrections} busy={busy} change={change} />
              : <Choices entry={entry} corrections={corrections} busy={busy} change={change} />)}
          </li>
        );
      })}
    </ul>
  );
}

function Lines({ items }: { items: string[] }) {
  return <ul className="lines">{items.map((item, i) => <li key={i}>{item}</li>)}</ul>;
}

/** Why nothing, or less than hoped, was worked out. */
function Unsettled({ result }: { result: DiscoveryResult }) {
  if (!result.unsettled.length) return null;
  return (
    <div className="note caution">
      <Lines items={result.unsettled.map((u) => (u.detail && u.detail !== u.message ? `${u.message} ${u.detail}` : u.message))} />
    </div>
  );
}

function Sample({ view, result }: { view: View; result: DiscoveryResult }) {
  const session = useSession();
  const memory = session.adding;
  const corrections = reconcile(memory, view);
  const busy = session.starting.has(slotOf(view.id));
  const { sample, changes } = result;
  const without = sample.no_match + sample.ambiguous + sample.failed;
  const why = whyNotSave(result, corrections);
  const count = (status: string) => changes.filter((c) => c.status === status).length;
  const changed = (['new', 'changed', 'removed'] as const).filter((s) => count(s)).map((s) => `${count(s)} ${s}`);
  const findings = result.findings.filter((f) => f.step !== 'fetcher' && f.step !== 'How the pages are read');
  const stray = view.job && (view.job.state === 'failed' || view.job.state === 'stopped') ? view.job : null;

  function check() {
    if (!corrections.values.size) {
      say(session, view, 'Change at least one choice first: press Correct beside a page.');
      return;
    }
    const body = { revision: view.revision, labels: labelsOf(result, corrections) };
    void act(session, view, 'check', async () => {
      const next = await api.checkCorrections(view.id, body, keyFor(memory, `check:${view.id}`, body));
      corrections.sent = true;
      started(session, 'check', next, 'check');
    });
  }

  function save() {
    if (why) return;
    const from = location.hash;
    void act(session, view, '', async () => {
      session.starting.add(`save:${view.id}`);
      session.changed();
      try {
        const { award } = await api.saveAward(view.id, view.revision);
        session.awards.open.add(award.id);
        session.data.delete('awards');
        leave(session, view.id, from, `${award.name} was added. Everyone can collect it now.`);
      } finally {
        session.starting.delete(`save:${view.id}`);
      }
    });
  }

  return (
    <>
      <p><b>{view.name}</b></p>
      {(stray || view.error) && (
        <div className="note caution">
          The last step {stray?.state === 'stopped' ? 'was stopped' : 'didn’t finish'}. Your earlier sample is kept.
          {' '}{view.error ?? stray?.error}
        </div>
      )}
      <div className="box">
        <div className="kpi">
          <div><b>{sample.total}</b><span>{sample.total === 1 ? 'link' : 'links'} in the sample</span></div>
          <div><b>{without}</b><span>{without === 1 ? 'page' : 'pages'} without a link or uncertain</span></div>
        </div>
        <p className="small">
          {plural(sample.pages_fetched, 'page')} read · {sample.no_match} without a link · {sample.ambiguous} uncertain
          {' '}· {sample.failed} couldn’t be read
        </p>
        <p>Check that these links lead to authors’ own websites.</p>
      </div>
      {result.confidence === 'low' && (
        <div className="note caution">
          Weak match: it takes the only outside link on each page. Pages with more than one are skipped. Check every row.
        </div>
      )}
      {result.warnings.length > 0 && <div className="note caution"><Lines items={result.warnings} /></div>}
      {view.check && (
        <div className="note bad" role="alert">
          <span>{view.check.reason || 'Your corrections couldn’t be used.'} The sample below is the one from before.</span>
          {view.check.warnings.length > 0 && <Lines items={view.check.warnings} />}
        </div>
      )}
      {changes.length > 0 && !view.check && (
        <div className="note" role="status">
          After your corrections: {changed.length ? changed.join(', ') : 'the sample is the same'}.
        </div>
      )}
      {[...result.unchecked, ...(view.check?.unchecked ?? [])].length > 0 && (
        <div className="note caution">
          <span>These pages couldn’t be read, so your choice on them wasn’t checked.</span>
          <Lines items={[...result.unchecked, ...(view.check?.unchecked ?? [])]} />
        </div>
      )}
      <Unsettled result={result} />
      {corrections.note && <div className="note caution" role="alert">{corrections.note}</div>}
      <Pages view={view} result={result} corrections={corrections} busy={busy} />
      {sample.publishers.length > 0 && (
        <div className="box">
          <h2>Left out as publishers’ links</h2>
          <Lines items={sample.publishers.map((p) => `${p.link} on ${p.page}: ${p.reason}`)} />
        </div>
      )}
      {(result.rule || findings.length > 0) && (
        <details className="box">
          <summary>Details</summary>
          <Lines items={[
            ...(result.rule ? [`Rule: ${result.rule}${result.confidence ? ` (${result.confidence} confidence)` : ''}`] : []),
            ...findings.map((f) => `${f.step}: ${f.choice}${f.confidence ? ` (${f.confidence} confidence)` : ''}. ${f.evidence}`),
          ]} />
        </details>
      )}
      <div className="box">
        <Note view={view} />
        {why && <p id="why-not-save" className="small">{why}</p>}
        <p className="small">Saving adds this award to the library for everyone. No Claude charge.</p>
        <div className="row actions">
          <Discard view={view} />
          {corrections.values.size > 0 && (
            <button type="button" className="link" disabled={busy}
                    onClick={() => { corrections.values.clear(); memory.notes.delete(view.id); session.changed(); }}>
              Undo my corrections
            </button>
          )}
          {result.pages.length > 0 && (
            <button type="button" disabled={busy} className={why && corrections.values.size ? 'primary' : ''} onClick={check}>
              Check my corrections
            </button>
          )}
          <button type="button" className={why ? '' : 'primary'} disabled={busy || !!why}
                  aria-describedby={why ? 'why-not-save' : undefined} onClick={save}>
            {session.starting.has(`save:${view.id}`) ? 'Saving…' : 'Approve and save'}
          </button>
        </div>
      </div>
    </>
  );
}

/** Nothing to check: what went wrong, and the two ways on. */
function Ended({ view }: { view: View }) {
  const error = view.error ?? view.job?.error;
  return (
    <>
      <p><b>{view.name}</b> · {view.url}</p>
      {error && <div className="note bad">{error}</div>}
      {view.result && <Unsettled result={view.result} />}
      {view.result?.reason && <div className="note caution">{view.result.reason}</div>}
      {!error && !view.result?.unsettled.length && !view.result?.reason && (
        <p>{view.state === 'stopped' ? 'Reading was stopped.' : 'No way to read this site could be worked out.'}</p>
      )}
      <p>Nothing was shared. Pages already read are not fetched again.</p>
      <Note view={view} />
      <div className="row actions">
        <Discard view={view} />
        <ReadAgain view={view} />
      </div>
    </>
  );
}

export function Discovery({ id }: { id: string }) {
  const session = useSession();
  useMemoryChanges();
  const state = useJobs();
  const live = state.jobs.find((j): j is DiscoverJob => j.kind === 'discover' && j.discovery_id === id);
  // While it is going, ask again whenever the job list says something new about it.
  const loaded = useLoad(slotOf(id), () => api.discovery(id), live && !ended(live) ? JSON.stringify(live) : state.version);
  const gone = loaded.error?.status === 404;
  const view = gone ? undefined : loaded.data;
  const job = view ? (live && (!view.job || live.created_at >= view.job.created_at) ? live : view.job) : null;
  useRestoreScroll(!!view);

  // Started elsewhere since the list was last asked for: ask, so that it is followed.
  const unfollowed = view?.state === 'working' && !live;
  useEffect(() => { if (unfollowed) session.jobs.poke(); }, [unfollowed, session]);
  useEffect(() => {
    if (!gone) return;
    if (session.tabs.awards === `#/add/${id}`) delete session.tabs.awards;
    session.jobs.forget(id);
  }, [gone, id, session]);

  let heading = 'Adding an award';
  let body = null;
  if (view) {
    if (view.state === 'working') {
      heading = job && !ended(job)
        ? describeJob(job, state.stopping.includes(job.id), session.adding.doing.get(job.id)).headline
        : 'Reading the award’s site';
      body = <Working view={view} job={job} />;
    } else if (view.state === 'question' && view.question) {
      heading = view.question.kind === 'extract' ? 'Which link belongs to each author?' : 'Which link leads to the winners?';
      body = <Ask view={view} question={view.question} />;
    } else if (view.state === 'result' && view.result && !nothingFound(view.result)) {
      heading = 'Check the sample';
      body = <Sample view={view} result={view.result} />;
    } else {
      heading = view.state === 'failed' || view.state === 'stopped' ? DISCOVERY_WORDS[view.state] : NOTHING_WORDS;
      body = <Ended view={view} />;
    }
  }
  return (
    <>
      <Heading>{heading}</Heading>
      <BackToLibrary />
      {gone && (
        <div className="box">
          <p>This isn’t here any more. If you had pressed Approve and save, the award is in the library.</p>
        </div>
      )}
      {!gone && <Problem error={loaded.error} retry={loaded.reload} />}
      {!view && !loaded.error && <p>Loading…</p>}
      {body}
    </>
  );
}
