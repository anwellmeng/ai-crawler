// The choices a person makes before a search starts. No React here.
import type { Review, StartBody } from './api';
import { money, number, plural } from './words';

export interface Choices {
  refresh: 'all' | 'choose' | 'none' | null;
  urls: string[];
  askAgain: boolean | null;
}
export const noChoices: Choices = { refresh: null, urls: [], askAgain: null };

export type Missing = Partial<Record<'refresh' | 'ask' | 'key', string>>;

export function missing(review: Review, choices: Choices): Missing {
  const found: Missing = {};
  if (review.outdated.length) {
    if (choices.refresh === null) found.refresh = 'Choose what to do with the older results.';
    else if (choices.refresh === 'choose' && !chosenUrls(review, choices).length) {
      found.refresh = 'Tick at least one website, or choose Reuse all.';
    }
  }
  if (review.charge_unknown.length && choices.askAgain === null) {
    found.ask = 'Choose whether to ask Claude about these websites again.';
  }
  if (!review.key.configured) found.key = 'Save your Claude key in Settings first.';
  else if (review.key.state === 'rejected') found.key = 'Anthropic refused your saved key. Save a working one in Settings first.';
  return found;
}

function chosenUrls(review: Review, choices: Choices): string[] {
  const picked = new Set(choices.urls);
  return review.outdated.filter((site) => picked.has(site.url)).map((site) => site.url);
}

export function startBody(review: Review, choices: Choices): StartBody {
  let refresh: StartBody['refresh'] = 'none';
  if (review.outdated.length && choices.refresh === 'all') refresh = 'all';
  if (review.outdated.length && choices.refresh === 'choose') refresh = chosenUrls(review, choices);
  return { seen: review.stamp, refresh, ask_again: review.charge_unknown.length ? choices.askAgain : null };
}

/** Websites that will be sent to Claude. Unclear ones count only once the person agrees. */
export function toAnalyse(review: Review, choices: Choices): number {
  let n = review.counts.new + review.counts.retry;
  if (choices.askAgain !== true) n -= review.charge_unknown.length;
  if (choices.refresh === 'all') n += review.outdated.length;
  if (choices.refresh === 'choose') n += chosenUrls(review, choices).length;
  return Math.max(0, n);
}

export function estimate(review: Review, choices: Choices): { amount: string; note: string } {
  const n = toAnalyse(review, choices);
  const open = (review.outdated.length > 0 && choices.refresh === null)
    || (review.charge_unknown.length > 0 && choices.askAgain === null);
  if (n === 0) {
    return open
      ? { amount: '', note: 'The cost depends on your choices above.' }
      : { amount: '', note: 'No websites need Claude, so this search has no Claude cost.' };
  }
  const { per_site, low_each, high_each } = review.estimate;
  const sites = `for ${plural(n, 'website')}${open ? ', before your choices above' : ''}`;
  if (per_site === null) {
    return { amount: '', note: "There isn't enough past usage to estimate the cost yet. You'll see the cost as the search runs." };
  }
  const low = money((low_each ?? per_site) * n);
  const high = money((high_each ?? per_site) * n);
  return {
    amount: low === high ? `About ${low}` : `About ${low} to ${high}`,
    note: `Claude cost ${sites}, charged to your key. An estimate from past searches, not a limit.`,
  };
}

/** When the list is different from what the person saw: keep the choices that
 * still apply, and say what changed. `pressed`: they had pressed Find contacts.
 * A choice that costs money never stretches to websites they haven't seen. */
export function applyNewReview(old: Review, next: Review, choices: Choices, pressed: boolean): { choices: Choices; message: string } {
  const names = { new: 'new', reuse: 'reused', outdated: 'older', retry: 'failed or unfinished before' } as const;
  const changes = (Object.keys(names) as (keyof typeof names)[])
    .filter((kind) => old.counts[kind] !== next.counts[kind])
    .map((kind) => `${names[kind]}: ${number(old.counts[kind])} before, ${number(next.counts[kind])} now`);
  if (old.total !== next.total) changes.unshift(`websites: ${number(old.total)} before, ${number(next.total)} now`);
  const outdated = new Set(next.outdated.map((site) => site.url));
  const older = new Set(old.outdated.map((site) => site.url));
  const moreOlder = choices.refresh === 'all' && next.outdated.some((site) => !older.has(site.url));
  const seen = new Set(old.charge_unknown);
  const more = next.charge_unknown.some((url) => !seen.has(url));
  const kept: Choices = {
    refresh: next.outdated.length && !moreOlder ? choices.refresh : null,
    urls: choices.urls.filter((url) => outdated.has(url)),
    askAgain: next.charge_unknown.length && !more ? choices.askAgain : null,
  };
  let message = pressed ? 'This list changed since you looked, so nothing was started.' : 'This list changed since you looked.';
  if (changes.length) message += ` Now ${changes.join('; ')}.`;
  if (moreOlder) message += ' More websites have an older result: choose again.';
  if (more) message += ' More websites may already have been charged: choose again.';
  return { choices: kept, message: `${message} Check the numbers, then press Find contacts.` };
}
