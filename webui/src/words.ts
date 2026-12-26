// Plain words for numbers, dates and job states. No React here.
import type { Award, CollectJob, DiscoverJob, DiscoveryState, EditionState, Job } from './api';

export const number = (n: number) => n.toLocaleString('en-US');
export const plural = (n: number, one: string, many = `${one}s`) => `${number(n)} ${n === 1 ? one : many}`;

export function money(amount: number): string {
  if (amount === 0) return '$0.00';
  if (amount < 0.01) return 'less than 1 cent';
  return `$${amount.toFixed(2)}`;
}

export function day(iso: string): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleDateString(undefined, { dateStyle: 'medium' });
}

export const runName = (item: { name?: string | null; file_name?: string | null }) =>
  item.name || item.file_name || 'Your search';

export const jobName = (job: Job) => (job.kind === 'search' ? runName(job) : job.title);

export const ended = (job: Job) => job.state === 'done' || job.state === 'stopped' || job.state === 'failed';

export const STEPS = ['Visit websites', 'Ask Claude', 'Look at missed contact pages', 'Ask Claude again'] as const;

export function stepOf(job: Job): number | null {
  if (job.step) return job.step;
  return job.phase === 'crawl' ? 1 : job.phase === 'analyze' ? 2 : job.phase === 'rescan' ? 3 : null;
}

export interface JobWords {
  /** Changes only when the state does, so it is safe to announce. */
  headline: string;
  detail: string;
  /** null: no bar. 'busy': something is happening but there is nothing to count. */
  bar: 'busy' | { done: number; total: number } | null;
  canStop: boolean;
  stopping: boolean;
}

const STARTING = [
  'Starting…', 'Starting the next step: asking Claude…',
  'Starting the next step: looking at missed contact pages…', 'Starting the next step: asking Claude again…',
];
const DOING = ['Visiting websites', 'Asking Claude', 'Looking at missed contact pages', 'Asking Claude again'];

export function ordinal(n: number): string {
  const tail = n % 100 >= 11 && n % 100 <= 13 ? 'th' : (['th', 'st', 'nd', 'rd'][n % 10] ?? 'th');
  return `${n}${tail}`;
}

/** "5 complete · 2 partial · 3 failed", only the ones that happened. */
export function editionCounts(editions: CollectJob['editions']): string {
  const { total, complete } = editions;
  if (total > 0 && complete === total) return `${plural(total, 'edition')} complete`;
  return (['complete', 'partial', 'failed', 'stopped'] as const)
    .filter((state) => editions[state] > 0).map((state) => `${number(editions[state])} ${state}`).join(' · ');
}

export const foundWords = (websites: number) => (websites ? `${plural(websites, 'website')} found` : 'No websites found');

function describeCollection(job: CollectJob, stopPressed: boolean): JobWords {
  const words: JobWords = { headline: '', detail: '', bar: null, canStop: true, stopping: false };
  if (ended(job)) {
    words.canStop = false;
    if (job.state !== 'done') {
      words.headline = job.state === 'stopped' ? 'Collection stopped' : 'Collection failed';
      words.detail = job.error ?? (job.sample ? 'Nothing was saved.' : 'Finished editions are kept.');
    } else if (job.sample) {
      words.headline = job.websites ? 'Sample ready' : 'No websites found';
      words.detail = job.websites ? `${plural(job.websites, 'link')} found. Nothing was saved.` : 'Nothing was saved.';
    } else {
      words.headline = foundWords(job.websites);
      words.detail = editionCounts(job.editions);
    }
    return words;
  }
  if (stopPressed || job.stopping || job.state === 'stopping') {
    return { ...words, headline: 'Stopping…', bar: 'busy', stopping: true,
             detail: job.sample ? 'Nothing is saved from a sample.' : 'Keeping the editions that are finished.' };
  }
  if (job.state === 'queued') return { ...words, headline: queuedWords(job.position) };
  if (job.starting) {
    return { ...words, headline: 'Starting…', detail: 'This usually takes one to two minutes.', bar: 'busy' };
  }
  const current = job.current ? `${job.current.award}, ${job.current.label}` : '';
  if (job.sample) return { ...words, headline: 'Trying a sample', detail: current, bar: 'busy' };
  const { done, total } = job.editions;
  const checked = total > 0 ? `${number(done)} of ${plural(total, 'edition')} checked` : '';
  // One edition takes minutes: the pages read show that it isn't stuck.
  const read = job.current?.pages ? `${plural(job.current.pages, 'page')} read` : '';
  return { ...words, headline: 'Collecting websites', detail: [current, read, checked].filter(Boolean).join(' · '),
           bar: total > 1 ? { done: Math.min(done, total), total } : 'busy' };
}

const queuedWords = (position: number | null) =>
  `Waiting for a free place${position ? ` · ${ordinal(position)} in line` : ''}`;

/** What the job now reading is doing for the person, when this page asked for it. */
export type Doing = 'answer' | 'check' | undefined;

function describeDiscovery(job: DiscoverJob, stopPressed: boolean, doing: Doing): JobWords {
  const words: JobWords = { headline: '', detail: '', bar: null, canStop: true, stopping: false };
  if (ended(job)) {
    words.canStop = false;
    words.detail = job.error ?? '';
    words.headline = job.state === 'stopped' ? DISCOVERY_WORDS.stopped
      : job.state === 'failed' ? DISCOVERY_WORDS.failed
      : job.outcome === 'question' ? DISCOVERY_WORDS.question
      : job.outcome === 'result' ? DISCOVERY_WORDS.result
      : job.outcome === 'nothing' ? NOTHING_WORDS : 'Finished';
    return words;
  }
  if (stopPressed || job.stopping || job.state === 'stopping') {
    return { ...words, headline: 'Stopping…', detail: 'Keeping the pages already read.', bar: 'busy', stopping: true };
  }
  if (job.state === 'queued') return { ...words, headline: queuedWords(job.position) };
  if (job.starting) {
    return { ...words, headline: 'Starting…', detail: 'This usually takes one to two minutes.', bar: 'busy' };
  }
  const headline = doing === 'answer' ? 'Using your answers'
    : doing === 'check' ? 'Checking your corrections' : 'Reading the award’s site';
  return { ...words, headline, detail: job.pages ? `${plural(job.pages, 'page')} read` : '', bar: 'busy' };
}

export const DISCOVERY_WORDS: Record<DiscoveryState, string> = {
  working: 'Reading the site…', question: 'Your answer is needed', result: 'Ready to check',
  failed: 'Couldn’t finish', stopped: 'Stopped',
};
export const NOTHING_WORDS = 'Couldn’t work out this site';

export function describeJob(job: Job, stopPressed = false, doing?: Doing): JobWords {
  if (job.kind === 'collect') return describeCollection(job, stopPressed);
  if (job.kind === 'discover') return describeDiscovery(job, stopPressed, doing);
  const words: JobWords = { headline: '', detail: '', bar: null, canStop: true, stopping: false };
  if (ended(job)) {
    words.canStop = false;
    words.headline = job.state === 'done' ? 'Search finished' : job.state === 'stopped' ? 'Search stopped' : 'Search failed';
    words.detail = job.error ?? (job.state === 'stopped' ? 'What was finished is kept.' : '');
    return words;
  }
  if (stopPressed || job.stopping || job.state === 'stopping') {
    return { ...words, headline: 'Stopping…', detail: 'Keeping what is finished.', bar: 'busy', stopping: true };
  }
  if (job.state === 'queued') return { ...words, headline: queuedWords(job.position) };
  if (job.state === 'waiting') {
    words.headline = 'Waiting for your other search, which is on the same websites';
    return words;
  }
  const step = stepOf(job) ?? 1;
  if (job.starting) {
    return { ...words, headline: STARTING[step - 1], detail: 'This usually takes one to two minutes.', bar: 'busy' };
  }
  words.headline = DOING[step - 1];
  const { done, total } = job.progress;
  if (total > 0) {
    words.detail = `${number(done)} of ${plural(total, 'website')}`;
    words.bar = { done: Math.min(done, total), total };
  } else {
    words.bar = 'busy';
  }
  return words;
}

export function costSoFar(job: Job): string {
  if (job.kind !== 'search') return 'No Claude charge';
  const unclear = job.charge_unknown ? ', not counting unclear charges' : '';
  if (ended(job)) return job.cost ? `Claude cost ${money(job.cost)}${unclear}` : `No Claude cost recorded${unclear}`;
  return job.cost ? `Claude cost so far ${money(job.cost)}${unclear}` : `No Claude cost yet${unclear}`;
}

export const STATUS_WORDS: Record<string, string> = {
  ok: 'Email found',
  'form only': 'Contact form only',
  'check by hand': 'Check by hand',
  'nothing found': 'Nothing found',
  'do not email': 'Do not email',
  repeat: 'Address already listed',
};
export const statusWords = (status: string) =>
  STATUS_WORDS[status] ?? (status ? status.charAt(0).toUpperCase() + status.slice(1) : 'No result yet');

export const ADDRESS_WORDS: Record<string, string> = {
  eligible: 'Can be emailed',
  listed: 'On the do-not-email list',
  dead: 'Domain can’t receive mail',
  unverified: 'Not confirmed, check by hand',
  repeat: 'Listed on an earlier website',
};
// 'check' is an address nobody has confirmed; its badge already says so.
export const TYPE_WORDS: Record<string, string> = { author: 'Author', rep: 'Representative', check: '' };

export const EDITION_WORDS: Record<EditionState, string> = {
  waiting: 'Waiting', running: 'Being checked', complete: 'Complete', partial: 'Partial', failed: 'Failed', stopped: 'Stopped',
};
export const EDITION_TONE: Record<EditionState, '' | 'good' | 'caution' | 'bad'> = {
  waiting: '', running: '', complete: 'good', partial: 'caution', failed: 'bad', stopped: 'caution',
};
export const unread = (pages: number) => `${plural(pages, 'page')} unread`;

export const ORIGIN_WORDS: Record<Award['origin'], string> = {
  'built in': 'Built in', copy: 'Changed by one of you', added: 'Added by one of you',
};
export const REFUSED = "This site doesn't let our server in. Collect it with the desktop app, save the website list and upload it under Find contacts.";
