import { useDeferredValue, useEffect, useMemo, useRef, useState } from 'react';
import type { Recipient } from '../api';
import { useSession } from '../context';
import { lostFocus, place } from '../focus';
import {
  actSlot, addressKey, block, blockAddressQuestion, blockDomainQuestion, domainOf, exclude, mailMatches, outsideWords,
  PAGE_SIZE, selectedWords, sharedRefusal, sortRecipients, visible, type MailFilters, type ResultsMemory,
} from '../results';
import { closeExport } from '../exports';
import { Confirm, Tag } from '../ui';
import { day, number, plural } from '../words';
import { ExportArea, PastExports } from './Export';

const SORTS: Record<string, string> = { list: 'Order of your list', address: 'Address, A to Z' };
const TYPES = { author: 'Author', rep: 'Agent or publicist' };

/** Asked where it was pressed: a row's address, or '' for the ticked ones. */
interface Asking { at: string; question: string; yes: string; entries: string[]; opener: HTMLElement }

const exportedWords = ({ date }: { date: string | null }) =>
  (date ? `Exported on: ${day(`${date}T12:00:00`)}` : 'Previously exported');

export function Mailing({ run, recipients, memory, change, website, going }: {
  run: string; recipients: Recipient[]; memory: ResultsMemory; change: () => void; website: (r: Recipient) => void;
  going: boolean;
}) {
  const session = useSession();
  const [asking, setAsking] = useState<Asking>();
  const filters = memory.mail;
  const set = (next: Partial<MailFilters>) => { memory.mail = { ...memory.mail, ...next }; change(); };
  const query = useDeferredValue(filters.query);
  const sorted = useMemo(() => sortRecipients(recipients, filters.sort), [recipients, filters.sort]);
  const matches = mailMatches({ ...filters, query }, memory.ticks);
  const found = visible(sorted, (r) => addressKey(r.address), matches, memory.marked.mail, filters.shown);
  const ticked = recipients.filter((r) => memory.ticks.get(addressKey(r.address))).map((r) => r.address);
  const busy = session.starting.has(actSlot(run));
  // After a block the rows are fetched anew and the one pressed is gone: to the list.
  const list = useRef<HTMLUListElement>(null);
  useEffect(() => {
    if (!memory.toList || busy) return;
    memory.toList = false;
    if (lostFocus() || document.activeElement?.tagName === 'H1') place(list.current);
  });

  const say = (text: string) => { memory.said = { bad: true, text }; change(); };
  const none = () => say('Tick at least one address first.');
  const askBlock = (at: string, addresses: string[], opener: HTMLElement) => {
    if (!addresses.length) return none();
    setAsking({ at, question: blockAddressQuestion(addresses), yes: 'Block', entries: addresses, opener });
  };
  const askDomain = (r: Recipient, opener: HTMLElement) => {
    const domain = domainOf(r.address);
    if (r.free_mail) { setAsking(undefined); return say(sharedRefusal(domain)); }
    setAsking({ at: r.address, question: blockDomainQuestion(domain), yes: 'Block domain', entries: [`@${domain}`], opener });
  };
  const setExcluded = (addresses: string[], excluded: boolean) => {
    setAsking(undefined);
    if (!addresses.length) return none();
    closeExport(memory);
    void exclude(session, run, memory, addresses, excluded);
  };
  const question = (at: string) => asking?.at === at && (
    <Confirm question={asking.question} yes={asking.yes}
             onYes={() => { setAsking(undefined); closeExport(memory); memory.toList = true; void block(session, run, memory, asking.entries); }}
             onNo={() => { setAsking(undefined); asking.opener.focus(); }} />
  );

  return (
    <>
      <div className="box export">
        <p><b>{selectedWords(recipients, memory.ticks, matches)}</b></p>
        <ExportArea run={run} memory={memory} change={change} ticked={ticked} going={going} />
        <div className="row">
          <span>Ticked addresses:</span>
          <button type="button" disabled={busy} onClick={() => setExcluded(ticked, true)}>Exclude</button>
          <button type="button" disabled={busy} onClick={() => setExcluded(ticked.filter((a) => memory.excluded.has(addressKey(a))), false)}>Include</button>
          <button type="button" disabled={busy} onClick={(e) => askBlock('', ticked, e.currentTarget)}>Add to do-not-email list…</button>
        </div>
        {question('')}
        <ul className="small muted">
          <li>Untick: Left out of this export. Tick it again to put it back.</li>
          <li>Exclude: Excluded from this search. Include to undo.</li>
          <li>Do-not-email list and domain blocks: for all three of you, in every search. Undo in Settings.</li>
        </ul>
      </div>
      <PastExports run={run} round={memory.round} />
      <div className="filters">
        <label>Search
          <input type="search" value={filters.query} onChange={(e) => set({ query: e.target.value, shown: PAGE_SIZE })} />
        </label>
        <label>Type
          <select aria-label="Type" value={filters.type} onChange={(e) => set({ type: e.target.value, shown: PAGE_SIZE })}>
            <option value="">All</option>
            <option value="author">{TYPES.author}</option>
            <option value="rep">{TYPES.rep}</option>
          </select>
        </label>
        <label>Ticked
          <select aria-label="Ticked" value={filters.ticked} onChange={(e) => set({ ticked: e.target.value, shown: PAGE_SIZE })}>
            <option value="">All</option>
            <option value="yes">Ticked</option>
            <option value="no">Not ticked</option>
          </select>
        </label>
        <label>Warnings
          <select aria-label="Warnings" value={filters.warning} onChange={(e) => set({ warning: e.target.value, shown: PAGE_SIZE })}>
            <option value="">All</option>
            <option value="publisher">May be the publisher</option>
            <option value="free">Free mail service</option>
            <option value="excluded">Excluded from this search</option>
            <option value="exported">Exported before</option>
          </select>
        </label>
        <label>Sort by
          <select aria-label="Sort by" value={filters.sort} onChange={(e) => set({ sort: e.target.value })}>
            {Object.entries(SORTS).map(([value, words]) => <option key={value} value={value}>{words}</option>)}
          </select>
        </label>
      </div>
      <p className="small" role="status">
        {found.matching === recipients.length ? '' : `${plural(found.matching, 'address', 'addresses')} of ${number(recipients.length)} match. `}
        {outsideWords(found.outside)}
      </p>
      {memory.explain.mail && <div className="note" data-hit tabIndex={-1}>{memory.explain.mail}</div>}
      {found.page.length > 0 && (
        <ul ref={list} className="box list sites">
          {found.page.map((r) => {
            const key = addressKey(r.address);
            const hit = memory.marked.mail.has(key);
            return (
              <li key={key} className={hit ? 'site hit' : 'site'} data-key={key} data-hit={hit || undefined} tabIndex={hit ? -1 : undefined}>
                <label className="option">
                  <input type="checkbox" aria-label={r.address} checked={!!memory.ticks.get(key)}
                         onChange={(e) => { memory.ticks.set(key, e.target.checked); closeExport(memory); change(); }} />
                  <span><b>{r.address}</b><small>{TYPES[r.type] ?? r.type}</small></span>
                </label>
                {(r.publisher_possible || r.free_mail || r.excluded || r.previously_exported) && (
                  <div className="row">
                    {r.publisher_possible && <Tag kind="caution">May be the publisher</Tag>}
                    {r.free_mail && <Tag>Free mail service</Tag>}
                    {r.excluded && <Tag kind="bad">Excluded from this search</Tag>}
                    {r.previously_exported && <Tag kind="caution">{exportedWords(r.previously_exported)}</Tag>}
                  </div>
                )}
                <ul className="small">{r.sites.map((url) => <li key={url}>{url}</li>)}</ul>
                <div className="row">
                  <button type="button" data-jump aria-label={`View website of ${r.address}`} onClick={() => website(r)}>View website</button>
                  <button type="button" disabled={busy} aria-label={`${r.excluded ? 'Include' : 'Exclude'} ${r.address}`}
                          onClick={() => setExcluded([r.address], !r.excluded)}>{r.excluded ? 'Include' : 'Exclude'}</button>
                  <button type="button" disabled={busy} aria-label={`Add to do-not-email list: ${r.address}`}
                          onClick={(e) => askBlock(r.address, [r.address], e.currentTarget)}>Add to do-not-email list…</button>
                  <button type="button" disabled={busy} aria-label={`Block entire domain of ${r.address}`}
                          onClick={(e) => askDomain(r, e.currentTarget)}>Block entire domain…</button>
                </div>
                {question(r.address)}
              </li>
            );
          })}
        </ul>
      )}
      {!found.total && recipients.length > 0 && <p>Nothing matches. Clear the search or the filters.</p>}
      {!recipients.length && <p>No address in this search can be emailed yet.</p>}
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
