// Plain words for numbers, dates and job states. No React here.
import type { Job } from './api';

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

export function describeJob(job: Job, stopPressed = false): JobWords {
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
  if (job.state === 'queued') {
    words.headline = 'Waiting for a free place';
    if (job.position) words.headline += ` · ${ordinal(job.position)} in line`;
    return words;
  }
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
