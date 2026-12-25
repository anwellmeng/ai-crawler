import { describe, expect, it } from 'vitest';
import { applyNewReview, estimate, missing, noChoices, startBody, toAnalyse } from '../src/review';
import { costSoFar, describeJob, money, ordinal } from '../src/words';
import { parse } from '../src/router';
import { job, review } from './fixtures';

const old = (n: number) => Array.from({ length: n }, (_, i) => ({ url: `https://old${i}.example`, age_days: 200 }));

describe('what must be chosen before a search', () => {
  it('asks only about what applies', () => {
    expect(missing(review(), noChoices)).toEqual({});
    const both = review({ outdated: old(2), charge_unknown: ['https://x.example'] });
    expect(Object.keys(missing(both, noChoices)).sort()).toEqual(['ask', 'refresh']);
    expect(missing(both, { refresh: 'none', urls: [], askAgain: false })).toEqual({});
    expect(missing(both, { refresh: 'choose', urls: ['https://gone.example'], askAgain: true })).toHaveProperty('refresh');
    expect(missing(review({ key: { configured: false, state: null } }), noChoices)).toHaveProperty('key');
    expect(missing(review({ key: { configured: true, state: 'rejected' } }), noChoices)).toHaveProperty('key');
  });

  it('sends only websites that are on the list', () => {
    const now = review({ outdated: old(2) });
    expect(startBody(now, { refresh: 'choose', urls: ['https://old1.example', 'https://gone.example'], askAgain: null }))
      .toEqual({ seen: 's1', refresh: ['https://old1.example'], ask_again: null });
    expect(startBody(review(), { refresh: 'all', urls: [], askAgain: true })).toEqual({ seen: 's1', refresh: 'none', ask_again: null });
  });
});

describe('the cost', () => {
  const now = review({ total: 20, counts: { new: 10, reuse: 3, outdated: 4, retry: 3 }, outdated: old(4), charge_unknown: ['https://x.example', 'https://y.example'] });

  it('counts what goes to Claude, and unclear ones only once agreed to', () => {
    expect(toAnalyse(now, noChoices)).toBe(11);
    expect(toAnalyse(now, { refresh: 'all', urls: [], askAgain: true })).toBe(17);
    expect(toAnalyse(now, { refresh: 'choose', urls: ['https://old0.example'], askAgain: false })).toBe(12);
  });

  it('is a range, and never $0 when it is not known', () => {
    expect(estimate(review(), noChoices).amount).toBe('About $0.05 to $0.20');
    const unknown = estimate(review({ estimate: { per_site: null, low_each: null, high_each: null } }), noChoices);
    expect(unknown.amount).toBe('');
    expect(unknown.note).toMatch(/isn't enough past usage/);
    expect(JSON.stringify(unknown)).not.toContain('$0');
    const nothing = review({ total: 2, counts: { new: 0, reuse: 2, outdated: 0, retry: 0 } });
    expect(estimate(nothing, noChoices).note).toMatch(/no Claude cost/);
    expect(money(0.001)).toBe('less than 1 cent');
  });
});

describe('a list that changed', () => {
  const before = review({ outdated: old(2), charge_unknown: ['https://x.example'], counts: { new: 8, reuse: 0, outdated: 2, retry: 0 } });

  it('keeps choices that still mean the same', () => {
    const next = { ...before, stamp: 's2', counts: { new: 7, reuse: 1, outdated: 2, retry: 0 } };
    const kept = { refresh: 'all', urls: [], askAgain: true } as const;
    const result = applyNewReview(before, next, { ...kept, urls: [] }, true);
    expect(result.choices).toEqual(kept);
    expect(result.message).toMatch(/nothing was started/);
    expect(applyNewReview(before, next, { ...kept, urls: [] }, false).message).not.toMatch(/started/);
  });

  it('never stretches a paid choice to websites that were not seen', () => {
    const next = review({ stamp: 's2', outdated: old(50), charge_unknown: ['https://x.example', 'https://z.example'] });
    const result = applyNewReview(before, next, { refresh: 'all', urls: ['https://old1.example'], askAgain: true }, true);
    expect(result.choices.refresh).toBeNull();
    expect(result.choices.askAgain).toBeNull();
    expect(result.choices.urls).toEqual(['https://old1.example']);
  });

  it('keeps a free choice', () => {
    const next = review({ stamp: 's2', outdated: old(50) });
    expect(applyNewReview(before, next, { refresh: 'none', urls: [], askAgain: null }, false).choices.refresh).toBe('none');
  });
});

describe('the words for a search', () => {
  it('says Starting at every step, with how long and a moving bar', () => {
    const said = ([1, 2, 3, 4] as const).map((step) => describeJob(job({ starting: true, step })));
    expect(said.map((s) => s.headline)).toEqual([
      'Starting…', 'Starting the next step: asking Claude…', 'Starting the next step: looking at missed contact pages…', 'Starting the next step: asking Claude again…']);
    for (const s of said) expect([s.detail, s.bar, s.canStop]).toEqual(['This usually takes one to two minutes.', 'busy', true]);
  });

  it('counts real websites, never time', () => {
    const words = describeJob(job({ progress: { done: 3, total: 10 } }));
    expect([words.headline, words.detail, words.bar]).toEqual(['Visiting websites', '3 of 10 websites', { done: 3, total: 10 }]);
    expect(describeJob(job({ progress: { done: 0, total: 0 } })).bar).toBe('busy');
  });

  it('says why it waits, stops or ended', () => {
    expect(describeJob(job({ state: 'queued', position: 2 })).headline).toBe('Waiting for a free place · 2nd in line');
    expect(describeJob(job({ state: 'waiting' })).headline).toMatch(/your other search/);
    expect(describeJob(job(), true)).toMatchObject({ headline: 'Stopping…', stopping: true });
    expect(describeJob(job({ state: 'failed', error: 'Out of credit.' }))).toMatchObject({ headline: 'Search failed', detail: 'Out of credit.', canStop: false });
    expect([1, 2, 3, 4, 11, 12, 13, 21, 22].map(ordinal)).toEqual(['1st', '2nd', '3rd', '4th', '11th', '12th', '13th', '21st', '22nd']);
  });

  it('is honest about charges that are not known', () => {
    expect(costSoFar(job({ cost: 0.05, charge_unknown: 2 }))).toBe('Claude cost so far $0.05, not counting unclear charges');
    expect(costSoFar(job())).toBe('No Claude cost yet');
  });
});

it('reads addresses, and nothing odd from them', () => {
  expect(parse('#/review/abc-1')).toEqual({ tab: 'find', view: 'review', id: 'abc-1' });
  expect(parse('#/results/<img src=x>')).toEqual({ tab: 'results', view: 'results', id: null });
  expect(parse('#/review/../../x')).toMatchObject({ view: 'find' });
  expect(parse('')).toMatchObject({ view: 'find' });
});
