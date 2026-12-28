// What Results remembers and does: two views of one search, ticks, jumps between
// the views, and the actions on addresses and websites. No React here.
import { api, ApiError, newKey, type Address, type Download, type ExportPreview, type PassAction, type PassPreview, type Recipient, type Results, type Website } from './api';
import type { Session } from './context';
import { go } from './router';
import { ended, money, number, plural, statusWords } from './words';

export const PAGE_SIZE = 200;
/** What one request may carry. */
const MAX_EXCLUDE = 5_000;
const MAX_TEXT = 20_000;

export type View = 'sites' | 'mail';
export interface SiteFilters { query: string; status: string; refused: boolean; sort: string; shown: number }
export interface MailFilters { query: string; type: string; ticked: string; warning: string; sort: string; shown: number }
interface Marks { sites: Set<string>; mail: Set<string> }
interface Explain { sites: string; mail: string }
/** The row a jump was made from, how far down the window it was, and the page's scroll. */
interface Place { from: string; top: number | null; scroll: number }
interface Frame extends Place { view: View; sites: SiteFilters; mail: MailFilters; marked: Marks; explain: Explain }
export interface ResultsMemory {
  view: View;
  sites: SiteFilters;
  mail: MailFilters;
  /** Websites whose sources are open. */
  open: Set<string>;
  /** Lower-case address to ticked. */
  ticks: Map<string, boolean>;
  excluded: Set<string>;
  /** The reply the ticks were last matched to. */
  synced?: Results;
  /** Rows a jump points at, and what it says about them. */
  marked: Marks;
  explain: Explain;
  back: Frame[];
  /** Where to scroll once the next page is drawn. */
  then?: { hit: true } | Place;
  /** Goes up to fetch the results again. */
  round: number;
  keepScroll?: number;
  /** A block was asked for: the focus goes to the list once it is back. */
  toList?: boolean;
  said?: { bad: boolean; text: string };
  /** The last retry or refresh sent, so a lost reply is asked for with the same key. */
  passKey?: { body: string; key: string };
  /** The export being previewed or saved. */
  export?: Exporting;
}

export interface Exporting {
  /** The ticked addresses it was asked for. */
  selection: string[];
  preview?: ExportPreview;
  /** A request, or the wait for the next one, is under way. */
  busy: boolean;
  /** The confirm has been sent and not answered. */
  sent: boolean;
  /** The ticks changed while the confirm was out: don't ask again. */
  stale?: boolean;
  changed?: boolean;
  /** Mail domains still being checked. */
  checking?: number;
  error?: string;
}

export const newResultsMemory = (): ResultsMemory => ({
  view: 'sites',
  sites: { query: '', status: '', refused: false, sort: 'list', shown: PAGE_SIZE },
  mail: { query: '', type: '', ticked: '', warning: '', sort: 'list', shown: PAGE_SIZE },
  open: new Set(), ticks: new Map(), excluded: new Set(),
  marked: { sites: new Set(), mail: new Set() }, explain: { sites: '', mail: '' }, back: [], round: 0,
});

export const addressKey = (address: string) => address.toLowerCase();
export const domainOf = (address: string) => address.slice(address.lastIndexOf('@') + 1).toLowerCase();

/** Keep the ticks of addresses that are still here; a new one takes its default,
 * and one that left is forgotten. Excluding unticks, including gives the default. */
export function syncTicks(memory: ResultsMemory, recipients: Recipient[]): void {
  const ticks = new Map<string, boolean>();
  const excluded = new Set<string>();
  for (const r of recipients) {
    const key = addressKey(r.address);
    let tick = memory.ticks.get(key) ?? r.selected_by_default;
    if (r.excluded) {
      excluded.add(key);
      if (!memory.excluded.has(key)) tick = false;
    } else if (memory.excluded.has(key)) tick = r.selected_by_default;
    ticks.set(key, tick);
  }
  memory.ticks = ticks;
  memory.excluded = excluded;
}

const compare = (a: string, b: string) => (a < b ? -1 : a > b ? 1 : 0);
const bare = (url: string) => url.replace(/^https?:\/\/(www\.)?/, '');

export const siteText = (site: Website) => [
  site.url, site.note, ...site.addresses.map((a) => a.address), ...site.contact_links,
  ...site.sources.flatMap((s) => [s.source_url, s.source_award]),
].join('\n').toLowerCase();

export const siteMatches = (filters: SiteFilters, status: string) => (site: Website, text: string) =>
  (!status || site.status === status) && (!filters.refused || site.refused)
  && text.includes(filters.query.trim().toLowerCase());

export function sortSites(sites: Website[], sort: string): Website[] {
  const sorted = [...sites];
  if (sort === 'url') sorted.sort((a, b) => compare(bare(a.url), bare(b.url)));
  if (sort === 'status') sorted.sort((a, b) => compare(statusWords(a.status), statusWords(b.status)));
  if (sort === 'checked') sorted.sort((a, b) => compare(a.checked_on ?? '~', b.checked_on ?? '~'));
  return sorted;
}

export const mailMatches = (filters: MailFilters, ticks: Map<string, boolean>) => (r: Recipient) => {
  const ticked = !!ticks.get(addressKey(r.address));
  if (filters.type && r.type !== filters.type) return false;
  if (filters.ticked === 'yes' && !ticked) return false;
  if (filters.ticked === 'no' && ticked) return false;
  if (filters.warning === 'publisher' && !r.publisher_possible) return false;
  if (filters.warning === 'free' && !r.free_mail) return false;
  if (filters.warning === 'excluded' && !r.excluded) return false;
  if (filters.warning === 'exported' && !r.previously_exported) return false;
  const sought = filters.query.trim().toLowerCase();
  return !sought || [r.address, ...r.sites].join('\n').toLowerCase().includes(sought);
};

export const sortRecipients = (recipients: Recipient[], sort: string) => (sort === 'address'
  ? [...recipients].sort((a, b) => compare(addressKey(a.address), addressKey(b.address))) : recipients);

/** The rows to draw: those that match plus those a jump points at, a page of
 * them, and any pointed-at row beyond the page. */
export function visible<T>(all: T[], key: (row: T) => string, matches: (row: T) => boolean,
                           marked: Set<string>, shown: number) {
  let matching = 0;
  let outside = 0;
  const rows = all.filter((row) => {
    if (matches(row)) { matching += 1; return true; }
    if (!marked.has(key(row))) return false;
    outside += 1;
    return true;
  });
  const page = [...rows.slice(0, shown), ...rows.slice(shown).filter((row) => marked.has(key(row)))];
  return { page, total: rows.length, matching, outside };
}

export const outsideWords = (n: number) =>
  (n ? `Showing ${n === 1 ? '1 match' : `${number(n)} matches`} your filters hide.` : '');

const REASONS: Record<Address['state'], [string, string, string]> = {
  eligible: ['can', 'can', 'be emailed'],
  listed: ['is', 'are', 'on the do-not-email list'],
  dead: ['has', 'have', 'a mail domain that can’t receive mail'],
  unverified: ['needs', 'need', 'checking by hand'],
  repeat: ['is', 'are', 'listed on an earlier website'],
};

/** Why a website has nobody on the Mailing list. */
export function whyNone(site: Website): string {
  if (!site.addresses.length) return 'No address was found on this website.';
  const parts = (Object.keys(REASONS) as Address['state'][]).filter((state) => state !== 'eligible').flatMap((state) => {
    const n = site.addresses.filter((a) => a.state === state).length;
    const [one, many, rest] = REASONS[state];
    return n ? [`${n} ${n === 1 ? one : many} ${rest}`] : [];
  });
  return `No address from this website can be emailed: ${parts.join(', ') || 'none is eligible'}.`;
}

const copy = (marked: Marks): Marks => ({ sites: new Set(marked.sites), mail: new Set(marked.mail) });

/** Go to the other view and point at `keys`. No tick changes. */
export function jump(memory: ResultsMemory, to: View, keys: string[], why: string, at: Place): void {
  memory.back.push({
    view: memory.view, sites: { ...memory.sites }, mail: { ...memory.mail },
    marked: copy(memory.marked), explain: { ...memory.explain }, ...at,
  });
  memory.marked = { sites: new Set(), mail: new Set() };
  memory.marked[to] = new Set(keys);
  memory.explain = { sites: '', mail: '' };
  memory.explain[to] = why;
  memory.view = to;
  memory.then = { hit: true };
}

export function back(memory: ResultsMemory): void {
  const frame = memory.back.pop();
  if (!frame) return;
  const { from, top, scroll, ...rest } = frame;
  Object.assign(memory, rest);
  memory.then = { from, top, scroll };
}

export function selectedWords(recipients: Recipient[], ticks: Map<string, boolean>, matches: (r: Recipient) => boolean) {
  const selected = recipients.filter((r) => ticks.get(addressKey(r.address)));
  const hidden = selected.filter((r) => !matches(r)).length;
  return `${number(selected.length)} selected${hidden ? `, ${number(hidden)} hidden by filters` : ''}`;
}

export const addressCount = (n: number) => plural(n, 'address', 'addresses');

export const blockAddressQuestion = (addresses: string[]) => (addresses.length === 1
  ? `Block ${addresses[0]} for all three of you? Nobody will be able to email it from any search. Undo in Settings.`
  : `Block these ${addressCount(addresses.length)} for all three of you? Nobody will be able to email them from any search. Undo in Settings.`);

export const sharedRefusal = (domain: string) => `${domain} is shared by many people. Block single addresses instead.`;
export const blockDomainQuestion = (domain: string) =>
  `Block everyone at ${domain} for all three of you? Nobody will be able to email anyone at that domain from any search. Undo in Settings.`;

/** Results seen before may show someone who is blocked now. */
export function forgetResults(session: Session): void {
  for (const key of [...session.data.keys()]) if (key.startsWith('results:')) session.data.delete(key);
}

/** A blocked address is gone from every search: if it comes back, it takes its default. */
export function forgetTicks(session: Session, entries: string[]): void {
  for (const memory of session.results.values()) {
    for (const key of [...memory.ticks.keys()]) {
      const domain = `@${domainOf(key)}`;
      if (entries.some((e) => e === key || (e.startsWith('@') && (domain === e || domain.endsWith(`.${e.slice(1)}`))))) {
        memory.ticks.delete(key);
      }
    }
  }
}

/** One action on a search's addresses at a time. */
export const actSlot = (run: string) => `results-act:${run}`;

async function act(session: Session, run: string, memory: ResultsMemory,
                   work: () => Promise<void>): Promise<void> {
  const slot = actSlot(run);
  if (session.starting.has(slot)) return;
  session.starting.add(slot);
  memory.said = undefined;
  session.changed();
  try {
    await work();
  } finally {
    session.starting.delete(slot);
    session.changed();
  }
}

/** Fetch the results again, and stay where the page is. */
export function refetch(memory: ResultsMemory): void {
  memory.keepScroll = window.scrollY;
  memory.round += 1;
}

const failureWords = (failure: ApiError, what: string) =>
  (failure.lost ? `It isn’t known whether that was ${what}. ${failure.message}` : failure.message);

export function exclude(session: Session, run: string, memory: ResultsMemory, addresses: string[],
                        excluded: boolean): Promise<void> {
  return act(session, run, memory, async () => {
    let changed = 0;
    try {
      for (let i = 0; i < addresses.length; i += MAX_EXCLUDE) {
        changed += (await api.exclude(run, addresses.slice(i, i + MAX_EXCLUDE), excluded)).changed;
      }
      memory.said = { bad: false, text: excluded ? `Excluded ${number(changed)}. Include to undo.` : `Included ${number(changed)}.` };
    } catch (failure) {
      if (!(failure instanceof ApiError)) throw failure;
      memory.said = { bad: true, text: failureWords(failure, excluded ? 'excluded' : 'included') };
    }
    refetch(memory);
  });
}

/** As few requests as the service's longest text allows. */
function batches(entries: string[]): string[][] {
  const found: string[][] = [];
  let length = MAX_TEXT;
  for (const entry of entries) {
    if (length + entry.length + 1 > MAX_TEXT) { found.push([]); length = 0; }
    found[found.length - 1].push(entry);
    length += entry.length + 1;
  }
  return found;
}

/** Put addresses, or one `@domain`, on the shared do-not-email list. */
export function block(session: Session, run: string, memory: ResultsMemory, entries: string[]): Promise<void> {
  return act(session, run, memory, async () => {
    let added = 0;
    let already = 0;
    const done: string[] = [];
    let failed: ApiError | undefined;
    try {
      for (const batch of batches(entries)) {
        const reply = await api.addBlocks(batch.join('\n'));
        added += reply.added.length;
        already += reply.already;
        done.push(...batch);
      }
    } catch (failure) {
      if (!(failure instanceof ApiError)) throw failure;
      failed = failure;
    }
    // After a refusal of the first request nothing has changed.
    if (failed && !failed.lost && !done.length) {
      memory.said = { bad: true, text: failed.message };
      return;
    }
    forgetTicks(session, done);
    const domain = entries[0].startsWith('@') ? entries[0].slice(1) : '';
    const before = already ? ` ${number(already)} ${already === 1 ? 'was' : 'were'} already on the list.` : '';
    const words = domain
      ? `Blocked everyone at ${domain}.${before} Undo in Settings.`
      : `Blocked ${addressCount(added)}.${before} Undo in Settings.`;
    memory.said = failed
      ? { bad: true, text: `${done.length ? `${words} The rest: ` : ''}${failureWords(failed, 'blocked')}` }
      : { bad: false, text: words };
    refetch(memory);
    forgetResults(session);
  });
}

export function passWords(action: PassAction, preview: PassPreview): string {
  const { websites, updated, estimate: e } = preview;
  if (!websites) {
    return updated
      ? `Show the newer result already found for ${plural(updated, 'website')}? Nothing is visited and Claude isn't asked.`
      : `There is nothing in this search to ${action}.`;
  }
  const also = updated
    ? ` ${number(updated)} more ${updated === 1 ? 'website' : 'websites'} will show a newer result already found, at no cost.` : '';
  const ask = `${action === 'retry' ? 'Retry' : 'Refresh'} ${plural(websites, 'website')}?`;
  const low = e.low ?? (e.low_each === null ? null : e.low_each * websites);
  const high = e.high ?? (e.high_each === null ? null : e.high_each * websites);
  if (e.per_site === null || low === null || high === null) return `${ask} There isn't enough past usage to estimate the cost.${also}`;
  const amounts = money(low) === money(high) ? money(low) : `${money(low)} to ${money(high)}`;
  return `${ask} Likely Claude cost: ${amounts}.${also}`;
}

export const passSlot = (run: string) => `pass:${run}`;

/** Start a retry or a refresh. Returns why it didn't. */
export async function startPass(session: Session, run: string, memory: ResultsMemory, action: PassAction,
                                urls: string[] | null, names: { file_name: string; name: string | null }): Promise<string | undefined> {
  const slot = passSlot(run);
  if (session.starting.has(slot)) return undefined;
  session.starting.add(slot);
  session.changed();
  const from = location.hash;
  const body = JSON.stringify([action, urls]);
  let kept = memory.passKey?.body === body ? memory.passKey : { body, key: newKey() };
  memory.passKey = kept;
  try {
    const known = new Set(session.jobs.getSnapshot().jobs.map((job) => job.id));
    let job = await api.pass(run, action, urls, kept.key);
    // The key's first use did arrive, and that job is already over: ask anew.
    if (ended(job) && known.has(job.id)) {
      kept = { body, key: newKey() };
      memory.passKey = kept;
      job = await api.pass(run, action, urls, kept.key);
    }
    memory.passKey = undefined;
    session.jobs.adopt({ ...job, file_name: job.file_name ?? names.file_name, name: job.name ?? names.name });
    session.data.delete(`results:${run}`);
    if (location.hash === from) go(`#/run/${run}`);
    return undefined;
  } catch (failure) {
    if (!(failure instanceof ApiError)) throw failure;
    if (!failure.lost) memory.passKey = undefined;
    else session.jobs.poke();
    return failure.message;
  } finally {
    session.starting.delete(slot);
    session.changed();
  }
}

export async function saveRefused(run: string): Promise<void> {
  saveFile(await api.refusedFile(run));
}

/** Hand a fetched file to the browser to save. */
export function saveFile({ blob, name }: Download): void {
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob);
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 60_000);
}
