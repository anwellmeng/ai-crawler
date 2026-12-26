import { describe, expect, it } from 'vitest';
import type { Award, CollectJob } from '../src/api';
import { againChoices, collectBody, reviewable, tickedKeys, titleOf, withoutComplete } from '../src/awards';
import { mergeJobs, subject } from '../src/jobs';
import { parse } from '../src/router';
import { costSoFar, describeJob } from '../src/words';
import { job } from './fixtures';

const edition = (key: string, sites: number | null = null) => ({
  key, label: key, complete: sites === null ? null : { date: '2026-12-01T00:00:00+00:00', sites }, attempt: null,
});
const award = (id: string, change: Partial<Award> = {}): Award => ({
  id, name: id, site: `https://${id}.test`, origin: 'added', version: 1, built_in_changed: false, verified: null, input: false,
  needs_start_pages: false, editions: [edition('a', 3), edition('b'), edition('c')], saved: null, ...change,
});
const gathering = (change: Partial<CollectJob> = {}): CollectJob => ({
  id: 'c1', kind: 'collect', run_id: null, state: 'running', phase: null, position: null, stopping: false, starting: false, step: null,
  error: null, created_at: '2026-12-25T10:00:00+00:00', started_at: null, ended_at: null, cost: 0, charge_unknown: 0, title: 'The BookFest',
  sample: false, editions: { done: 3, total: 10, complete: 3, partial: 0, failed: 0, stopped: 0 },
  current: { award: 'The BookFest', label: 'Fall 2024', pages: 4 }, websites: 70, ...change,
});

describe('choosing', () => {
  it('starts with the editions that have no complete collection', () => {
    expect(withoutComplete(award('x'))).toEqual(['b', 'c']);
  });
  it('sends exactly what is ticked and still exists, in the award’s order', () => {
    const ticks = new Map([['x', new Set(['c', 'gone', 'a'])], ['y', new Set<string>()]]);
    expect(collectBody([award('x'), award('y')], ticks, false)).toEqual({
      sample: false, awards: [{ id: 'x', version: 1, mode: 'custom', editions: ['a', 'c'] }],
    });
    expect(tickedKeys(award('x'), undefined)).toEqual([]);
  });
  it('sends a sample’s choice again, without what somebody removed', () => {
    const chosen = [{ id: 'x', version: 1, mode: 'custom' as const, editions: ['a', 'gone'] }];
    expect(againChoices(chosen, new Map())).toEqual(chosen);
    expect(againChoices(chosen, new Map([['x', award('x', { version: 4 })]]))).toEqual([{ ...chosen[0], version: 4, editions: ['a'] }]);
  });
  it('knows what can be reviewed', () => {
    expect(reviewable(award('x'))).toBe(true);
    expect(reviewable(award('x', { editions: [edition('b')] }))).toBe(false);
  });
  it('names a collection as the service does', () => {
    expect(titleOf(['A'])).toBe('A');
    expect(titleOf(['A', 'B', 'C'])).toBe('A and 2 more');
  });
});

describe('a collection among the jobs', () => {
  it('is its own subject, and never replaces another', () => {
    const { jobs } = mergeJobs([], [gathering(), gathering({ id: 'c2' }), job()]);
    expect(jobs.map(subject)).toEqual(expect.arrayContaining(['c1', 'c2', job().run_id]));
    expect(jobs).toHaveLength(3);
  });
  it('says what is counted', () => {
    expect(describeJob(gathering())).toMatchObject({
      headline: 'Collecting websites', detail: 'The BookFest, Fall 2024 · 4 pages read · 3 of 10 editions checked', bar: { done: 3, total: 10 } });
    expect(describeJob(gathering({ starting: true }))).toMatchObject({ headline: 'Starting…', detail: 'This usually takes one to two minutes.' });
    const done = { state: 'done' as const, websites: 170, editions: { done: 10, total: 10, complete: 5, partial: 2, failed: 3, stopped: 0 } };
    expect(describeJob(gathering(done))).toMatchObject({ headline: '170 websites found', detail: '5 complete · 2 partial · 3 failed' });
    expect(describeJob(gathering({ ...done, sample: true, websites: 5 })).detail).toContain('Nothing was saved');
    expect(costSoFar(gathering())).toBe('No Claude charge');
  });
  it('has its own addresses', () => {
    expect(parse('#/collection/c1')).toEqual({ tab: 'awards', view: 'collection', id: 'c1' });
    expect(parse('#/collection/<x>').view).toBe('awards');
    expect(parse('#/choose').tab).toBe('awards');
  });
});
