import { useDeferredValue, useMemo, type ReactNode } from 'react';
import type { Website } from '../api';
import {
  outsideWords, PAGE_SIZE, siteMatches, siteText, sortSites, visible, type ResultsMemory, type SiteFilters,
} from '../results';
import { Tag } from '../ui';
import { ADDRESS_WORDS, day, number, plural, statusWords, TYPE_WORDS } from '../words';

const TONE: Record<string, '' | 'good' | 'caution' | 'bad'> = { ok: 'good', 'check by hand': 'caution', 'do not email': 'bad' };
const SORTS: Record<string, string> = {
  list: 'Order of your list', url: 'Website, A to Z', status: 'Status', checked: 'Checked, oldest first',
};

interface RowActions {
  memory: ResultsMemory;
  change: () => void;
  emails: (site: Website) => void;
  /** null: nothing can be refreshed now. */
  refresh: ((site: Website, opener: HTMLElement) => void) | null;
  /** The question asked about this row, drawn under it. */
  asking: (url: string) => ReactNode;
}

function SiteRow({ site, memory, change, emails, refresh, asking }: RowActions & { site: Website }) {
  const open = memory.open.has(site.url);
  const hit = memory.marked.sites.has(site.url);
  return (
    <li className={hit ? 'site hit' : 'site'} data-key={site.url} data-hit={hit || undefined} tabIndex={hit ? -1 : undefined}>
      <div className="site-head">
        <h2>{site.url}</h2>
        <Tag kind={TONE[site.status]}>{statusWords(site.status)}</Tag>
        {site.refused && <Tag kind="caution">Refused our server</Tag>}
        <small>{site.checked_on === 'age unknown' ? 'Checked: date unknown' : site.checked_on ? `Checked ${day(`${site.checked_on}T12:00:00`)}` : site.failed ? 'Couldn’t be read' : 'Not checked yet'}</small>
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
      {site.contact_links.length > 0 && <p className="small">Contact pages: {site.contact_links.join(', ')}</p>}
      {site.note && <p className="small">Note: {site.note}</p>}
      {site.refreshing && <p className="small">Waiting to be refreshed.</p>}
      {site.refresh_error && !site.note.includes('Refresh on') && <p className="small">Refresh failed: {site.refresh_error}</p>}
      {site.sources.some((s) => s.source_url || s.source_award) && (
        <div className="small">
          <button type="button" className="link more" aria-expanded={open} aria-label={`${open ? 'Hide' : 'Show'} ${plural(site.sources.length, 'source')} of ${site.url}`}
                  onClick={() => { if (open) memory.open.delete(site.url); else memory.open.add(site.url); change(); }}>
            {open ? 'Hide' : 'Show'} {plural(site.sources.length, 'source')}
          </button>
          {open && (
            <ul>{site.sources.map((s, i) => <li key={i}>{[s.source_award, s.source_url].filter(Boolean).join(' · ')}</li>)}</ul>
          )}
        </div>
      )}
      <div className="row">
        <button type="button" data-jump aria-label={`View emails of ${site.url}`} onClick={() => emails(site)}>View emails</button>
        {refresh && !!site.checked_on && !site.refreshing && (
          <button type="button" aria-label={`Refresh ${site.url}`} onClick={(e) => refresh(site, e.currentTarget)}>Refresh</button>
        )}
      </div>
      {asking(site.url)}
    </li>
  );
}

export function Websites({ websites, ...row }: RowActions & { websites: Website[] }) {
  const { memory, change } = row;
  const filters = memory.sites;
  const set = (next: Partial<SiteFilters>) => { memory.sites = { ...memory.sites, ...next }; change(); };
  const query = useDeferredValue(filters.query);
  const texts = useMemo(() => new Map(websites.map((site) => [site, siteText(site)])), [websites]);
  const statuses = useMemo(() => {
    const found = new Map<string, number>();
    for (const site of websites) found.set(site.status, (found.get(site.status) ?? 0) + 1);
    return found;
  }, [websites]);
  const refused = websites.filter((site) => site.refused).length;
  // A choice that has gone since the last visit filters nothing out.
  const status = statuses.has(filters.status) ? filters.status : '';
  const sorted = useMemo(() => sortSites(websites, filters.sort), [websites, filters.sort]);
  const matches = siteMatches({ ...filters, query, refused: filters.refused && refused > 0 }, status);
  const found = visible(sorted, (s) => s.url, (s) => matches(s, texts.get(s) ?? ''), memory.marked.sites, filters.shown);

  return (
    <>
      <div className="filters">
        <label>Search
          <input type="search" value={filters.query} onChange={(e) => set({ query: e.target.value, shown: PAGE_SIZE })} />
        </label>
        <label>Status
          <select aria-label="Status" value={status} onChange={(e) => set({ status: e.target.value, shown: PAGE_SIZE })}>
            <option value="">All ({number(websites.length)})</option>
            {[...statuses].map(([value, n]) => <option key={value} value={value}>{statusWords(value)} ({number(n)})</option>)}
          </select>
        </label>
        <label>Sort by
          <select aria-label="Sort by" value={filters.sort} onChange={(e) => set({ sort: e.target.value })}>
            {Object.entries(SORTS).map(([value, words]) => <option key={value} value={value}>{words}</option>)}
          </select>
        </label>
      </div>
      {refused > 0 && (
        <label className="option">
          <input type="checkbox" checked={filters.refused} onChange={(e) => set({ refused: e.target.checked, shown: PAGE_SIZE })} />
          <span>Refused our server ({number(refused)})</span>
        </label>
      )}
      <p className="small" role="status">
        {found.matching === websites.length ? '' : `${plural(found.matching, 'website')} of ${number(websites.length)} match. `}
        {outsideWords(found.outside)}
      </p>
      {memory.explain.sites && <div className="note" data-hit tabIndex={-1}>{memory.explain.sites}</div>}
      {found.page.length > 0 && (
        <ul className="box list sites">{found.page.map((site) => <SiteRow key={site.url} site={site} {...row} />)}</ul>
      )}
      {!found.total && websites.length > 0 && <p>Nothing matches. Clear the search or choose another status.</p>}
      {!websites.length && <p>This search has no websites.</p>}
      {found.total > filters.shown && (
        <div className="row">
          <button type="button" onClick={() => set({ shown: filters.shown + PAGE_SIZE })}>
            Show {number(Math.min(PAGE_SIZE, found.total - filters.shown))} more
          </button>
          <span className="small">Showing {number(found.page.length)} of {number(found.total)}</span>
        </div>
      )}
    </>
  );
}
