import { useEffect, useLayoutEffect, useState } from 'react';
import { api, type Results as ResultsData, type Run, type Website } from '../api';
import { useJobs, useLoad, useMemoryChanges, useRestoreScroll, useSession } from '../context';
import {
  actSlot, addressKey, back, jump, newResultsMemory, selectedWords, syncTicks, whyNone, type ResultsMemory,
} from '../results';
import { go } from '../router';
import { Heading, Problem, useReturnFocus } from '../ui';
import { day, ended, number, plural, runName } from '../words';
import { ReportButton } from './Export';
import { Mailing } from './Mailing';
import { PassAsk, Refused, type Asked } from './ResultsAsk';
import { Websites } from './Websites';

const rowOf = (key: string) =>
  [...document.querySelectorAll<HTMLElement>('main [data-key]')].find((row) => row.dataset.key === key);

/** Scroll, and again once the rows now in sight have their real heights. */
function settle(scroll: () => void): void {
  scroll();
  requestAnimationFrame(() => requestAnimationFrame(scroll));
}

/** Scroll where a jump or Back asked, once the view is drawn. */
function arrive(memory: ResultsMemory): void {
  const then = memory.then;
  if (!then) return;
  memory.then = undefined;
  if ('hit' in then) {
    const target = document.querySelector<HTMLElement>('main li[data-hit]') ?? document.querySelector<HTMLElement>('main [data-hit]');
    target?.focus({ preventScroll: true });
    settle(() => target?.scrollIntoView?.({ block: 'center' }));
    return;
  }
  const row = rowOf(then.from);
  const { top, scroll } = then;
  // By the row the jump was made from: rows out of sight only have guessed heights.
  if (row && top !== null) {
    settle(() => {
      row.scrollIntoView?.();
      window.scrollBy(0, row.getBoundingClientRect().top - top);
    });
  } else window.scrollTo(0, scroll);
  row?.querySelector<HTMLElement>('[data-jump]')?.focus({ preventScroll: true });
}

function Views({ data, memory, going }: { data: ResultsData; memory: ResultsMemory; going: boolean }) {
  const session = useSession();
  const [asked, setAsked] = useState<Asked>();
  const change = session.changed;
  const recipients = data.recipients ?? [];
  const { view } = memory;
  const retry = going ? 0 : data.actions?.retry ?? 0;
  const refresh = going ? 0 : data.actions?.refresh ?? 0;
  const refused = data.websites.filter((site) => site.refused).length;
  const eligible = data.counts.recipients?.eligible;
  useLayoutEffect(() => arrive(memory));

  const leaving = (key: string) => ({ top: rowOf(key)?.getBoundingClientRect().top ?? null, scroll: window.scrollY, from: key });
  const emails = (site: Website) => {
    const keys = recipients.filter((r) => r.sites.includes(site.url)).map((r) => addressKey(r.address));
    jump(memory, 'mail', keys, keys.length ? '' : whyNone(site), leaving(site.url));
    change();
  };
  const show = (next: 'sites' | 'mail') => { memory.view = next; change(); };
  const ask = (at: string, action: Asked['action'], urls: string[] | null, opener: HTMLElement) => {
    setAsked({ at, action, urls, opener });
  };
  const asking = (at: string) => asked?.at === at && (
    <PassAsk key={`${asked.at}:${asked.action}`} run={data.run} memory={memory} asked={asked} close={() => setAsked(undefined)} />
  );
  const ticked = selectedWords(recipients, memory.ticks, () => true);

  return (
    <>
      <p>
        <b>{plural(data.websites.length, 'website')}</b>
        {eligible !== undefined && <> · <b>{plural(eligible, 'address', 'addresses')}</b> that can be emailed</>}
        . One website can give several addresses.
      </p>
      {(retry > 0 || refresh > 0) && (
        <div className="row">
          {retry > 0 && <button type="button" onClick={(e) => ask('retry', 'retry', null, e.currentTarget)}>Retry failed ({number(retry)})</button>}
          {refresh > 0 && <button type="button" onClick={(e) => ask('refresh', 'refresh', null, e.currentTarget)}>Refresh all… ({number(refresh)})</button>}
        </div>
      )}
      {asking('retry')}
      {asking('refresh')}
      {refused > 0 && <Refused run={data.run.id} count={refused} />}
      <div className="row switch" role="group" aria-label="View">
        <button type="button" aria-pressed={view === 'sites'} onClick={() => show('sites')}>Websites</button>
        <button type="button" aria-pressed={view === 'mail'} onClick={() => show('mail')}>Mailing list</button>
        {memory.back.length > 0 && <button type="button" onClick={() => { back(memory); change(); }}>← Back</button>}
      </div>
      {view === 'sites' && (
        <>
          <p className="small">{ticked} on the Mailing list.</p>
          <ReportButton run={data.run.id} going={going} />
          <Websites websites={data.websites} memory={memory} change={change} emails={emails} asking={asking}
                    refresh={refresh > 0 ? (site, opener) => ask(site.url, 'refresh', [site.url], opener) : null} />
        </>
      )}
      {view === 'mail' && (
        <Mailing run={data.run.id} recipients={recipients} memory={memory} change={change} going={going}
                 website={(r) => { jump(memory, 'sites', r.sites, '', leaving(addressKey(r.address))); change(); }} />
      )}
    </>
  );
}

function Said({ memory }: { memory: ResultsMemory }) {
  const session = useSession();
  if (!memory.said) return null;
  return (
    <div className={memory.said.bad ? 'toast note bad' : 'toast note'} role={memory.said.bad ? 'alert' : 'status'}>
      <span>{memory.said.text}</span>
      <button type="button" onClick={() => { memory.said = undefined; session.changed(); }}>Close</button>
    </div>
  );
}

function Rename({ run, done }: { run: Run; done: (next?: Run) => void }) {
  const [name, setName] = useState(run.name ?? '');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string>();
  async function save() {
    setSaving(true);
    try {
      done(await api.rename(run.id, name.trim() || null));
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Something went wrong.');
      setSaving(false);
    }
  }
  return (
    <form className="box rename" onSubmit={(e) => { e.preventDefault(); void save(); }}
          onKeyDown={(e) => { if (e.key === 'Escape') done(); }}>
      <label>Name of this search (leave empty to use the file name)
        <input type="text" autoFocus maxLength={120} value={name} onChange={(e) => setName(e.target.value)} />
      </label>
      <Problem error={error} />
      <div className="row">
        <button type="submit" className="primary" disabled={saving}>{saving ? 'Saving…' : 'Save name'}</button>
        <button type="button" onClick={() => done()}>Cancel</button>
      </div>
    </form>
  );
}

function RunResults({ id, onRenamed }: { id: string; onRenamed: () => void }) {
  const session = useSession();
  const state = useJobs();
  useMemoryChanges();
  const job = state.jobs.find((j) => j.run_id === id);
  let memory = session.results.get(id);
  if (!memory) {
    memory = newResultsMemory();
    session.results.set(id, memory);
  }
  // Reload when this run's search starts or ends, not at every step of its progress,
  // and after an action on its addresses.
  const loaded = useLoad(`results:${id}`, () => api.results(id), `${job && !ended(job) ? job.id : ''}|${memory.round}`);
  const [renaming, setRenaming] = useState(false);
  const [renameButton, backToRename] = useReturnFocus<HTMLButtonElement>(renaming);
  const [tries, setTries] = useState(0);
  const data = loaded.data;
  if (data?.recipients && memory.synced !== data) {
    syncTicks(memory, data.recipients);
    memory.synced = data;
  }
  useRestoreScroll(!!data);
  const kept = memory;
  useLayoutEffect(() => {
    if (!data || kept.keepScroll === undefined || session.starting.has(actSlot(id))) return;
    window.scrollTo(0, kept.keepScroll);
    kept.keepScroll = undefined;
  }, [data, kept, id, session]);
  // What was said about an action belongs to this visit.
  useEffect(() => () => { kept.said = undefined; }, [kept]);

  const unchecked = data?.unchecked_domains ?? 0;
  const { reload } = loaded;
  useEffect(() => {
    if (!unchecked) return;
    let timer: ReturnType<typeof setTimeout>;
    const ask = () => {
      if (document.visibilityState === 'hidden') return;
      clearTimeout(timer);
      timer = setTimeout(() => { setTries((n) => n + 1); reload(); }, Math.min(60_000, 3_000 * 2 ** tries));
    };
    ask();
    document.addEventListener('visibilitychange', ask);
    return () => { clearTimeout(timer); document.removeEventListener('visibilitychange', ask); };
    // loaded.error too: a failed reply must be followed by another try.
  }, [unchecked, tries, data, loaded.error, reload]);

  return (
    <>
      <Problem error={loaded.error} retry={loaded.error?.status === 404 ? undefined : loaded.reload} />
      {!data && !loaded.error && <p>Loading results…</p>}
      {data && loaded.error?.status !== 404 && (
        <>
          {!renaming && (
            <div className="row">
              <span className="grow run-name"><b>{runName(data.run)}</b>{data.run.name && <small> {data.run.file_name}</small>}</span>
              <button ref={renameButton} type="button" onClick={() => setRenaming(true)}>Rename</button>
              <a className="button" href={`#/run/${id}`}>Progress</a>
            </div>
          )}
          {renaming && (
            <Rename run={data.run} done={(next) => {
              backToRename();
              setRenaming(false);
              if (next) { loaded.set({ ...data, run: next }); onRenamed(); }
            }} />
          )}
          {job && !ended(job) && (
            <div className="note">
              <span>This search is still going. Results fill in as it runs.</span>
              <button type="button" onClick={loaded.reload}>Update results</button>
            </div>
          )}
          {unchecked > 0 && <div className="note">Still checking {plural(unchecked, 'mail domain')}…</div>}
          <Views data={data} memory={memory} going={!!job && !ended(job)} />
        </>
      )}
      <Said memory={memory} />
    </>
  );
}

export function Results({ id }: { id: string | null }) {
  const session = useSession();
  const { version } = useJobs();
  const runs = useLoad('runs', () => api.runs(), version);
  const list = runs.data?.runs ?? [];
  // Without an id, stay on the one picked last, else the newest.
  const current = id ?? list[0]?.id ?? null;
  useEffect(() => {
    if (!id && current) session.tabs.results = `#/results/${current}`;
  }, [id, current, session]);
  return (
    <>
      <Heading>Results</Heading>
      <Problem error={runs.error} retry={runs.reload} />
      {!runs.data && !runs.error && <p>Loading…</p>}
      {runs.data && !current && <div className="box"><p>No searches yet.</p><a className="button primary" href="#/find">Find contacts</a></div>}
      {list.length > 0 && (
        <label className="picker">Which search
          <select aria-label="Which search" value={current ?? ''} onChange={(e) => go(`#/results/${e.target.value}`)}>
            {current && !list.some((r) => r.id === current) && <option value={current}>An older search</option>}
            {list.map((run) => (
              <option key={run.id} value={run.id}>{runName(run)} · {day(run.created_at)}</option>
            ))}
          </select>
        </label>
      )}
      {current && <RunResults key={current} id={current} onRenamed={runs.reload} />}
    </>
  );
}
