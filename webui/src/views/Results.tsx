import { useDeferredValue, useEffect, useMemo, useState } from 'react';
import { api, type Results as ResultsData, type Run, type Website } from '../api';
import { useJobs, useLoad, useRestoreScroll, useSession, type ResultsMemory } from '../context';
import { go } from '../router';
import { Heading, Problem, Tag } from '../ui';
import { ADDRESS_WORDS, day, ended, number, plural, runName, statusWords, TYPE_WORDS } from '../words';

export const PAGE_SIZE = 200;
const TONE: Record<string, '' | 'good' | 'caution' | 'bad'> = { ok: 'good', 'check by hand': 'caution', 'do not email': 'bad' };
const SORTS: Record<string, string> = {
  list: 'Order of your list', url: 'Website, A to Z', status: 'Status', checked: 'Checked, oldest first',
};

const haystack = (site: Website) => [
  site.url, site.note, ...site.addresses.map((a) => a.address), ...site.contact_links,
  ...site.sources.flatMap((s) => [s.source_url, s.source_award]),
].join('\n').toLowerCase();

function SiteRow({ site, memory }: { site: Website; memory: ResultsMemory }) {
  const [open, setOpen] = useState(memory.open.has(site.url));
  return (
    <li className="site">
      <div className="site-head">
        <h2>{site.url}</h2>
        <Tag kind={TONE[site.status]}>{statusWords(site.status)}</Tag>
        <small>{site.checked_on === 'age unknown' ? 'Checked: date unknown' : site.checked_on ? `Checked ${day(`${site.checked_on}T12:00:00`)}` : 'Not checked yet'}</small>
      </div>
      {site.addresses.length > 0 && (
        <ul className="addresses">
          {site.addresses.map((a, i) => (
            <li key={i}>
              <b>{a.address}</b>
              <Tag kind={a.state === 'eligible' ? 'good' : a.state === 'unverified' ? 'caution' : 'bad'}>{ADDRESS_WORDS[a.state] ?? a.state}</Tag>
              <small>{[TYPE_WORDS[a.type] ?? a.type, a.page && `Found on ${a.page}`].filter(Boolean).join(' · ')}</small>
            </li>
          ))}
        </ul>
      )}
      {site.contact_links.length > 0 && <p className="small">Contact pages: {site.contact_links.join(' , ')}</p>}
      {site.note && <p className="small">Note: {site.note}</p>}
      {site.sources.some((s) => s.source_url || s.source_award) && (
        <div className="small">
          <button type="button" className="link more" aria-expanded={open} aria-label={`Sources of ${site.url}`}
                  onClick={() => { if (open) memory.open.delete(site.url); else memory.open.add(site.url); setOpen(!open); }}>
            {open ? 'Hide' : 'Show'} {plural(site.sources.length, 'source')}
          </button>
          {open && (
            <ul>{site.sources.map((s, i) => <li key={i}>{[s.source_award, s.source_url].filter(Boolean).join(' · ')}</li>)}</ul>
          )}
        </div>
      )}
    </li>
  );
}

function Rows({ data, memory }: { data: ResultsData; memory: ResultsMemory }) {
  const [, redraw] = useState(0);
  const change = (next: Partial<ResultsMemory>) => { Object.assign(memory, next); redraw((n) => n + 1); };
  const query = useDeferredValue(memory.query.trim().toLowerCase());
  const indexed = useMemo(() => data.websites.map((site) => ({ site, text: haystack(site) })), [data]);
  const statuses = useMemo(() => {
    const found = new Map<string, number>();
    for (const site of data.websites) found.set(site.status, (found.get(site.status) ?? 0) + 1);
    return found;
  }, [data]);
  // A status that has gone since the last visit filters nothing out.
  const status = statuses.has(memory.status) ? memory.status : '';
  const rows = useMemo(() => {
    const kept = indexed.filter((r) => (!status || r.site.status === status) && (!query || r.text.includes(query))).map((r) => r.site);
    const text = (a: string, b: string) => (a < b ? -1 : a > b ? 1 : 0);
    const bare = (url: string) => url.replace(/^https?:\/\/(www\.)?/, '');
    if (memory.sort === 'url') kept.sort((a, b) => text(bare(a.url), bare(b.url)));
    if (memory.sort === 'status') kept.sort((a, b) => text(statusWords(a.status), statusWords(b.status)));
    if (memory.sort === 'checked') kept.sort((a, b) => text(a.checked_on ?? '~', b.checked_on ?? '~'));
    return kept;
  }, [indexed, status, query, memory.sort]);
  const eligible = data.counts.recipients?.eligible;

  return (
    <>
      <p>
        <b>{plural(data.websites.length, 'website')}</b>
        {eligible !== undefined && <> · <b>{plural(eligible, 'address', 'addresses')}</b> that can be emailed</>}
        . One website can give several addresses.
      </p>
      <p className="muted small">Choosing and exporting addresses comes later. For now you can read the results here.</p>
      <div className="filters">
        <label>Search
          <input type="search" value={memory.query} onChange={(e) => change({ query: e.target.value, shown: PAGE_SIZE })} />
        </label>
        <label>Status
          <select aria-label="Status" value={status} onChange={(e) => change({ status: e.target.value, shown: PAGE_SIZE })}>
            <option value="">All ({number(data.websites.length)})</option>
            {[...statuses].map(([value, n]) => <option key={value} value={value}>{statusWords(value)} ({number(n)})</option>)}
          </select>
        </label>
        <label>Sort by
          <select aria-label="Sort by" value={memory.sort} onChange={(e) => change({ sort: e.target.value })}>
            {Object.entries(SORTS).map(([value, words]) => <option key={value} value={value}>{words}</option>)}
          </select>
        </label>
      </div>
      <p className="small" role="status">
        {rows.length === data.websites.length ? '' : `${plural(rows.length, 'website')} of ${number(data.websites.length)} match.`}
      </p>
      {rows.length > 0 && (
        <ul className="box list sites">{rows.slice(0, memory.shown).map((site) => <SiteRow key={site.url} site={site} memory={memory} />)}</ul>
      )}
      {!rows.length && data.websites.length > 0 && <p>Nothing matches. Clear the search or choose another status.</p>}
      {!data.websites.length && <p>This search has no websites.</p>}
      {rows.length > memory.shown && (
        <div className="row">
          <button type="button" onClick={() => change({ shown: memory.shown + PAGE_SIZE })}>
            Show {number(Math.min(PAGE_SIZE, rows.length - memory.shown))} more
          </button>
          <span className="small">Showing {number(memory.shown)} of {number(rows.length)}</span>
        </div>
      )}
    </>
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
  const job = state.jobs.find((j) => j.run_id === id);
  // Reload when this run's search starts or ends, not at every step of its progress.
  const loaded = useLoad(`results:${id}`, () => api.results(id), job && !ended(job) ? job.id : '');
  const [renaming, setRenaming] = useState(false);
  const [tries, setTries] = useState(0);
  let memory = session.results.get(id);
  if (!memory) {
    memory = { query: '', status: '', sort: 'list', shown: PAGE_SIZE, open: new Set() };
    session.results.set(id, memory);
  }
  const data = loaded.data;
  useRestoreScroll(!!data);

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
              <button type="button" onClick={() => setRenaming(true)}>Rename</button>
              <a href={`#/run/${id}`}>Progress</a>
            </div>
          )}
          {renaming && (
            <Rename run={data.run} done={(next) => {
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
          <Rows data={data} memory={memory} />
        </>
      )}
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
