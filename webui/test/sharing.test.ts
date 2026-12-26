import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Award, Awards, AwardVersion, Differences, RemovedAward } from '../src/api';
import { againChoices, drop, forget, newAwardsMemory, settle, withAward, withoutAward } from '../src/awards';
import { Session } from '../src/context';
import { parse } from '../src/router';
import { changeWords, cutList, differenceLines, editionsLine, who } from '../src/sharing';
import { removeAward, restoreAward, startCollection } from '../src/start';
import { service } from './fixtures';

const award = (id: string, change: Partial<Award> = {}): Award => ({
  id, name: `The ${id}`, site: `https://${id}.test`, origin: 'added', version: 1, built_in_changed: false, verified: null, input: false,
  needs_start_pages: false, editions: [{ key: 'a', label: 'A', complete: null, attempt: null }], saved: null, ...change,
});
const gone = (id: string, change: Partial<RemovedAward> = {}): RemovedAward => ({
  id, name: `The ${id}`, site: `https://${id}.test`, version: 2, restore: 1, by: 'Ben', you: false, at: '2026-12-26T10:00:00+00:00', ...change });
const list = (awards: Award[], removed: RemovedAward[] = [], problems: Awards['problems'] = []): Awards => ({ awards, removed, problems });
const labels = (n: number) => Array.from({ length: n }, (_, i) => `E${i}`);
const differs = (change: Partial<Differences> = {}): Differences => ({
  only_in_file: [], only_here: [], in_both: [], recipe_same: true, name_same: true, start_pages_kept: false, ...change });
const version = (change: Partial<AwardVersion> = {}): AwardVersion => ({
  version: 1, change: 'added', removed: false, name: 'x', editions: 1, current: true, usable: true, by: null, you: false, at: '', ...change });

describe('the words', () => {
  it('names who did it, without guessing', () => {
    expect([who({ by: 'Ann', you: true }), who({ by: 'Ann', you: false }), who({ by: null, you: false })]).toEqual(['you', 'Ann', 'somebody']);
  });
  it('counts what it leaves out', () => {
    expect(editionsLine(12, labels(10))).toMatch(/^12 editions: E0, .*E9 and 2 more$/);
    expect([editionsLine(1, ['All']), editionsLine(0, [])]).toEqual(['1 edition: All', 'No editions yet']);
    expect(cutList(labels(10))).not.toContain('more');
    expect(cutList(labels(11))).toMatch(/E9 and 1 more$/);
  });
  it('says every difference, and only those', () => {
    expect(differenceLines(differs(), 'A')).toEqual(['Reads the site the same way.']);
    const all = differenceLines(differs({ only_in_file: ['2026'], only_here: ['2019'], recipe_same: false, name_same: false, start_pages_kept: true }), 'New', 'Old');
    expect(all).toHaveLength(5);
    expect(all.join(' ')).toMatch(/Only in the file: 2026.*Only in the library: 2019.*different way.*“New”.*“Old”.*winners pages are kept/);
  });
  it('tells a removal from going back to the built-in one', () => {
    expect(changeWords(version({ change: 'restored', removed: true }), true)).toBe('Went back to the built-in version');
    expect(changeWords(version({ change: 'restored' }), true)).toBe('Restored');
    expect(changeWords(version({ change: 'removed', removed: true }), false)).toBe('Removed');
  });
  it('has its own address', () => {
    expect(parse('#/import')).toEqual({ tab: 'awards', view: 'import', id: null });
  });
});

describe('an award that went', () => {
  it('leaves everything that was chosen, with a sentence', () => {
    const memory = newAwardsMemory();
    settle(memory, list([award('x'), award('y')]));
    memory.selected = new Set(['x', 'y']);
    memory.plan = ['x', 'y'];
    memory.ticks.set('x', new Set(['a']));
    memory.pages.set('x', 'typed');
    expect(settle(memory, list([award('y')], [gone('x')]))).toBe(true);
    expect([[...memory.selected], memory.plan, memory.ticks.has('x')]).toEqual([['y'], ['y'], false]);
    expect(memory.dropped).toEqual(['The x was removed from the library by somebody.']);
    expect(memory.pages.get('x')).toBe('typed');
    expect(settle(memory, list([award('y')], [gone('x')]))).toBe(false);      // said once
    settle(memory, list([award('x'), award('y')]));
    expect(memory.gone.size).toBe(0);
  });
  it('is not news when nobody was using it, nor called removed when it can’t be read', () => {
    const memory = newAwardsMemory();
    settle(memory, list([award('x'), award('y')]));
    expect(settle(memory, list([]))).toBe(false);
    expect(memory.dropped).toEqual([]);
    drop(memory, ['x'], list([], [], [{ id: 'x', message: 'bad' }]));
    expect(memory.dropped).toEqual(['The x can’t be read any more.']);
  });
  it('isn’t collected again after a sample', () => {
    const chosen = [{ id: 'x', version: 1, mode: 'custom' as const, editions: ['a'] }];
    expect(againChoices(chosen, new Map(), new Set(['x']))).toEqual([]);
  });
  it('comes and goes in the list', () => {
    const without = withoutAward(list([award('x'), award('y')]), gone('x'));
    expect([without.awards.map((a) => a.id), without.removed?.map((r) => r.id)]).toEqual([['y'], ['x']]);
    const back = withAward(without, award('x', { version: 3 }));
    expect([back.awards.map((a) => a.id), back.removed]).toEqual([['y', 'x'], []]);
  });
  it('is forgotten without a word when they did it themselves', () => {
    const memory = newAwardsMemory();
    memory.selected.add('x');
    forget(memory, 'x');
    expect([memory.selected.size, memory.dropped, memory.gone.has('x')]).toEqual([0, [], true]);
  });
});

describe('changing the library', () => {
  let session: Session;
  beforeEach(() => {
    vi.stubGlobal('location', { hash: '#/awards' });
    session = new Session({ name: 'Ann', email: '' } as never, () => {});
    session.data.set('awards', list([award('x', { version: 4 }), award('y')]));
    session.awards.selected.add('x');
  });
  afterEach(() => { vi.unstubAllGlobals(); });
  const listing = () => session.data.get('awards') as Awards;

  it('removes once, however often it is pressed', async () => {
    const { to } = service({ 'POST /api/awards/x/remove': { body: { removed: gone('x') } } });
    await Promise.all([removeAward(session, listing().awards[0]!), removeAward(session, listing().awards[0]!)]);
    expect(to('POST /api/awards/x/remove').map((c) => c.body)).toEqual([{ version: 4 }]);
    expect(listing().removed?.map((r) => r.id)).toEqual(['x']);
    expect([session.awards.notice, session.awards.dropped]).toEqual([expect.stringContaining('was removed for everyone'), []]);
  });
  it('shows what is there when somebody was faster', async () => {
    service({ 'POST /api/awards/x/remove': { status: 409, body: { detail: 'x', award: award('x', { version: 5 }) } } });
    await removeAward(session, listing().awards[0]!);
    expect(listing().awards[0]!.version).toBe(5);
    expect(session.awards.said).toMatchObject({ id: 'x', bad: true, text: expect.stringContaining('Nothing was changed') });
  });
  it('doesn’t claim to know after a lost reply', async () => {
    service({ 'POST /api/awards/x/restore': 'lost', 'GET /api/awards': { body: list([award('x', { version: 5 })]) } });
    await restoreAward(session, 'x', 'The x', 4, 2);
    expect(session.awards.said?.text).toContain('isn’t known');
    expect(listing().awards[0]!.version).toBe(5);
  });
  it('says so when the reply was lost and the award went', async () => {
    service({ 'POST /api/awards/x/remove': 'lost', 'GET /api/awards': { body: list([award('y')], [gone('x', { you: true })]) } });
    await removeAward(session, listing().awards[0]!);
    expect(session.awards.notice).toContain('no longer in the library');
    expect(session.awards.selected.size).toBe(0);
  });
  it('starts nothing when one of the chosen went, and keeps the others', async () => {
    const { to } = service({ 'POST /api/awards/collect': { status: 409, body: { detail: 'x', award: null } },
                             'GET /api/awards': { body: list([award('y')], [gone('x')]) } });
    settle(session.awards, listing());
    session.awards.plan = ['x', 'y'];
    const choice = (id: string) => ({ id, version: 1, mode: 'custom' as const, editions: ['a'] });
    await startCollection(session, { awards: [choice('x'), choice('y')], sample: false }, 'two');
    expect(to('POST /api/awards/collect')).toHaveLength(1);
    expect(session.awards.plan).toEqual(['y']);
    expect(session.awards.dropped).toEqual(['The x was removed from the library by somebody.']);
    expect(session.awards.note?.text).toBe('Nothing was started. Press Collect again for the others.');
  });
});
