import { describe, expect, it } from 'vitest';
import type { Discovery, DiscoverJob, DiscoveryResult, Question } from '../src/api';
import {
  answerBody, answersFor, correctionsFor, keyFor, labelsOf, newAddingMemory, nothingFound, reconcile, sameSite, stillNeeded,
  unanswered, whyNotSave,
} from '../src/adding';
import { mergeJobs, subject } from '../src/jobs';
import { parse } from '../src/router';
import { costSoFar, describeJob, jobName } from '../src/words';
import { job } from './fixtures';

const link = (url: string) => ({ url, text: '', label: '', context: '' });
const page = (name: string, ...urls: string[]) => ({ page: `https://award.test/${name}`, title: name, links: urls.map(link) });
const A = 'https://a.test/', B = 'https://b.test/', C = 'https://c.test/';
const asks: Question = { id: 'q1', kind: 'extract', text: '?', pages: [page('1', A, B), page('2', A, B), page('3', A, B)] };
const where: Question = { id: 'q2', kind: 'structure', text: '?', page: 'https://award.test/', title: '', links: [{ url: A, text: '', in_chrome_region: false }] };
const result = (change: Partial<DiscoveryResult> = {}): DiscoveryResult => ({
  ready: true, per_page: 'one', rule: '', confidence: 'high',
  sample: { rows: [], total: 2, pages_fetched: 2, failed: 0, no_match: 0, ambiguous: 0, publishers: [] },
  pages: [{ ...page('1', A, B), current: A }, { ...page('2', A, B), current: null }],
  findings: [], unsettled: [], changes: [], conflicts: [], unchecked: [], warnings: [], reason: '', labels_used: 0, ...change,
});
const view = (change: Partial<Discovery> = {}): Discovery => ({
  id: 'd1', name: 'Harbor', url: 'https://award.test/', state: 'result', updated_at: '', created_at: '', job: null, revision: 1, error: null,
  question: null, result: result(), check: null, ...change,
});
const reading = (change: Partial<DiscoverJob> = {}): DiscoverJob => ({
  id: 'j9', kind: 'discover', discovery_id: 'd1', run_id: null, state: 'running', phase: 'discover', position: null, stopping: false, starting: false,
  step: null, error: null, created_at: '2026-12-25T10:00:00+00:00', started_at: null, ended_at: null, cost: 0, charge_unknown: 0, title: 'Harbor',
  pages: 0, outcome: null, ...change,
});

describe('answering', () => {
  it('sends nothing while one is missing', () => {
    const answers = answersFor(newAddingMemory(), 'd1', 'q1');
    answers.picks.set(asks.pages[0].page, 0);
    expect(unanswered(asks, answers)).toEqual([asks.pages[1].page, asks.pages[2].page]);
    expect(answerBody(asks, answers)).toBeNull();
    expect([stillNeeded(1), stillNeeded(2)]).toEqual(['1 question still needs an answer', '2 questions still need an answer']);
  });
  it('counts the first link and "None of these" as answers', () => {
    const answers = answersFor(newAddingMemory(), 'd1', 'q1');
    [0, -1, 1].forEach((pick, i) => answers.picks.set(asks.pages[i].page, pick));
    expect(answerBody(asks, answers)).toEqual({ question_id: 'q1', index: null,
      picks: { 'https://award.test/1': 0, 'https://award.test/2': -1, 'https://award.test/3': 1 } });
    const one = answersFor(newAddingMemory(), 'd1', 'q2');
    expect(answerBody(where, one)).toBeNull();
    one.picks.set('', 0);
    expect(answerBody(where, one)).toEqual({ question_id: 'q2', picks: null, index: 0 });
  });
  it('never uses an answer for another question or award', () => {
    const memory = newAddingMemory();
    answersFor(memory, 'd1', 'q1').picks.set('x', 0);
    expect(answersFor(memory, 'd1', 'q1').picks.size).toBe(1);
    expect(answersFor(memory, 'd1', 'q2').picks.size).toBe(0);
    expect(answersFor(memory, 'd2', 'q1').picks.size).toBe(0);
  });
  it('sends the same thing again under the same key, and another under a new one', () => {
    const memory = newAddingMemory();
    const first = keyFor(memory, 's', { a: 1 });
    expect(keyFor(memory, 's', { a: 1 })).toBe(first);
    expect(keyFor(memory, 't', { a: 1 })).not.toBe(first);
    expect(keyFor(memory, 's', { a: 2 })).not.toBe(first);
  });
});

describe('correcting', () => {
  it('says only what was changed', () => {
    const memory = newAddingMemory();
    const mine = correctionsFor(memory, 'd1', 1);
    mine.values.set('https://award.test/1', null);
    expect(labelsOf(result(), mine)).toEqual({ 'https://award.test/1': null });
    mine.values.set('https://award.test/1', new Set([B]));
    expect(labelsOf(result({ per_page: 'many' }), mine)).toEqual({ 'https://award.test/1': { [A]: true, [B]: false } });
  });
  it('forgets them once they were checked, and keeps them when no rule was found', () => {
    const memory = newAddingMemory();
    const mine = reconcile(memory, view());
    mine.values.set('https://award.test/1', B);
    mine.sent = true;
    const same = reconcile(memory, view({ check: { reason: 'No rule', conflicts: [], unchecked: [], warnings: [], labels_used: 2 } }));
    expect([same.values.size, same.sent]).toEqual([1, false]);
    same.sent = true;
    expect(reconcile(memory, view({ revision: 2 })).values.size).toBe(0);
    expect(reconcile(memory, view({ revision: 2 })).note).toBe('');
  });
  it('says when the sample changed underneath, and drops what fits no more', () => {
    const memory = newAddingMemory();
    const mine = reconcile(memory, view());
    mine.values.set('https://award.test/1', B).set('https://award.test/2', A);
    const next = result({ pages: [{ ...page('1', A, C), current: A }, { ...page('2', A, B), current: null }] });
    const kept = reconcile(memory, view({ revision: 2, result: next }));
    expect([...kept.values.keys()]).toEqual(['https://award.test/2']);
    expect(kept.note).toContain('1 correction no longer applied and was removed');
    expect(reconcile(memory, view({ revision: 2, result: next })).note).toBe(kept.note);
  });
  it('leaves them alone while a check is going', () => {
    const memory = newAddingMemory();
    const mine = reconcile(memory, view());
    mine.values.set('https://award.test/1', B);
    mine.sent = true;
    expect(reconcile(memory, view({ state: 'working' })).sent).toBe(true);
  });
  it('knows why it can’t be saved', () => {
    const mine = correctionsFor(newAddingMemory(), 'd1', 1);
    expect(whyNotSave(result(), mine)).toBe('');
    expect(whyNotSave(result({ ready: false, reason: 'Because.' }), mine)).toBe('Because.');
    expect(whyNotSave(result({ ready: false, sample: { ...result().sample, total: 0 } }), mine)).toContain('nothing to save');
    mine.values.set('https://award.test/1', null);
    expect(whyNotSave(result(), mine)).toContain('Check your corrections first');
    expect([nothingFound(result()), nothingFound(result({ per_page: null }))]).toEqual([false, true]);
  });
});

describe('an award being added, among the jobs', () => {
  it('shows only its latest step', () => {
    const older = reading({ id: 'j8', state: 'done', outcome: 'question', created_at: '2026-12-25T09:00:00+00:00' });
    const { jobs } = mergeJobs([older], [reading(), job()]);
    expect(jobs.map((j) => j.id)).toEqual(expect.arrayContaining(['j9', job().id]));
    expect(jobs).toHaveLength(2);
    expect([subject(reading()), jobName(reading()), costSoFar(reading())]).toEqual(['d1', 'Harbor', 'No Claude charge']);
  });
  it('says what is going on', () => {
    expect(describeJob(reading({ starting: true }))).toMatchObject({ headline: 'Starting…', detail: 'This usually takes one to two minutes.' });
    expect(describeJob(reading({ pages: 7 }))).toMatchObject({ headline: 'Reading the award’s site', detail: '7 pages read', bar: 'busy' });
    expect(describeJob(reading(), false, 'answer').headline).toBe('Using your answers');
    expect(describeJob(reading(), false, 'check').headline).toBe('Checking your corrections');
    const words = (outcome: DiscoverJob['outcome']) => describeJob(reading({ state: 'done', outcome })).headline;
    expect([words('question'), words('result'), words('nothing')]).toEqual(['Your answer is needed', 'Ready to check', 'Couldn’t work out this site']);
    expect(describeJob(reading({ state: 'failed', error: 'x' }))).toMatchObject({ headline: 'Couldn’t finish', detail: 'x', canStop: false });
  });
  it('has its own addresses, and warns about a site the library has', () => {
    expect(parse('#/add')).toEqual({ tab: 'awards', view: 'add', id: null });
    expect(parse('#/add/d1')).toEqual({ tab: 'awards', view: 'add', id: 'd1' });
    const awards = [{ site: 'https://www.award.test' }];
    expect(sameSite(awards, ' https://award.test/winners ')).toBe(awards[0]);
    expect(sameSite(awards, 'https://other.test/')).toBeUndefined();
    expect(sameSite(awards, 'award')).toBeUndefined();
  });
});
