// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { SearchJob } from '../src/api';
import { delayAfter, JobStore, mergeJobs } from '../src/jobs';
import { job, run, service } from './fixtures';

let store: JobStore;
const LIST = 'GET /api/jobs';
const tick = (ms = 0) => vi.advanceTimersByTimeAsync(ms);
const see = (state: 'visible' | 'hidden') => {
  Object.defineProperty(document, 'visibilityState', { value: state, configurable: true });
  document.dispatchEvent(new Event('visibilitychange'));
};

beforeEach(() => {
  vi.useFakeTimers();
  sessionStorage.clear();
  see('visible');
  store = new JobStore();
});
afterEach(() => {
  store.dispose();
  vi.useRealTimers();
});

it('asks every five seconds while a search is going, and not at all when none is', async () => {
  let going = true;
  const s = service({ [LIST]: () => ({ body: { jobs: [job(going ? {} : { state: 'done' })] } }) });
  store.start();
  await tick();
  expect(s.to(LIST)).toHaveLength(1);
  await tick(15_000);
  expect(s.to(LIST)).toHaveLength(4);
  going = false;
  await tick(5_000);
  await tick(3_600_000);      // an hour open on the desk: the database stays asleep
  expect(s.to(LIST)).toHaveLength(5);
});

it('is quiet while nobody looks, and asks at once on return', async () => {
  const s = service({ [LIST]: { body: { jobs: [job()] } } });
  store.start();
  await tick();
  see('hidden');
  await tick(600_000);
  expect(s.to(LIST)).toHaveLength(1);
  see('visible');
  await tick();
  expect(s.to(LIST)).toHaveLength(2);
});

it('stays quiet when it is hidden while an answer is on its way', async () => {
  const s = service({ [LIST]: async () => {
    await new Promise((done) => setTimeout(done, 1_000));
    return { body: { jobs: [job()] } };
  } });
  store.start();
  await tick();
  see('hidden');
  await tick(600_000);
  expect(s.to(LIST)).toHaveLength(1);
});

it('never has two questions open, however often it is poked', async () => {
  let open = 0;
  let most = 0;
  const s = service({ [LIST]: async () => {
    most = Math.max(most, ++open);
    await new Promise((done) => setTimeout(done, 300));
    open -= 1;
    return { body: { jobs: [job()] } };
  } });
  store.start();
  for (let i = 0; i < 20; i++) store.poke();
  await tick(1_000);
  expect(most).toBe(1);
  expect(s.to(LIST).length).toBeLessThanOrEqual(3);
});

it('backs off, says contact was lost, and recovers', async () => {
  let down = false;
  const s = service({ [LIST]: () => (down ? 'lost' : { body: { jobs: [job()] } }) });
  store.start();
  await tick();
  down = true;
  await tick(5_000 + 5_000 + 10_000);
  expect(store.getSnapshot().lost).toBe(true);
  const before = s.to(LIST).length;
  await tick(600_000);
  expect(s.to(LIST).length - before).toBeLessThanOrEqual(13);
  expect([1, 2, 3, 9].map(delayAfter)).toEqual([5_000, 10_000, 20_000, 60_000]);
  down = false;
  await tick(60_000);
  expect(store.getSnapshot().lost).toBe(false);
});

it('ignores an answer older than what the person just did', async () => {
  const s = service({
    [LIST]: async (_, n) => {
      if (n === 2) await new Promise((done) => setTimeout(done, 2_000));
      return { body: { jobs: [job(n >= 3 ? { state: 'stopped' } : {})] } };
    },
    'POST /api/jobs/j1/stop': { body: job({ state: 'stopped' }) },
  });
  store.start();
  await tick();
  await tick(5_000);      // the second question is on its way, and slow
  void store.stop(job());
  await tick();
  expect(store.getSnapshot().jobs[0]?.state).toBe('stopped');
  await tick(2_000);      // the old "running" arrives
  expect(store.getSnapshot().jobs[0]?.state).toBe('stopped');
  expect(s.to('POST /api/jobs/j1/stop')).toHaveLength(1);
});

it('shows Stopping before the reply, and stops once', async () => {
  const s = service({ [LIST]: { body: { jobs: [job()] } }, 'POST /api/jobs/j1/stop': 'never' });
  store.start();
  await tick();
  void store.stop(job());
  void store.stop(job());
  expect(store.getSnapshot().stopping).toEqual(['j1']);
  await tick();
  expect(s.to('POST /api/jobs/j1/stop')).toHaveLength(1);
});

const ended = job({ state: 'stopped' });
const RESUME = 'POST /api/runs/run1/resume';

it('resumes once when the reply is lost and it is pressed again', async () => {
  const s = service({ [LIST]: { body: { jobs: [ended] } }, 'GET /api/runs/run1': { body: run({ job: ended }) },
                      [RESUME]: (_, n) => (n === 1 ? 'lost' : { body: job({ id: 'j2', created_at: '2026-12-25T11:00:00Z' }) }) });
  store.start();
  await tick();
  await store.resume('run1', 'authors.csv');
  expect(store.getSnapshot().errors['run1']).toMatch(/Couldn't reach/);
  await store.resume('run1', 'authors.csv');
  const keys = s.to(RESUME).map((c) => c.key);
  expect(keys).toHaveLength(2);
  expect(keys[0]).toBe(keys[1]);
});

it('can resume again after a lost reply whose search has since stopped too', async () => {
  const second = job({ id: 'j2', created_at: '2026-12-25T11:00:00Z' });
  let now: SearchJob = ended;
  const s = service({
    [LIST]: () => ({ body: { jobs: [now] } }), 'GET /api/runs/run1': () => ({ body: run({ job: now }) }),
    [RESUME]: (_, n) => {
      if (n > 1) return { body: job({ id: 'j3', created_at: '2026-12-25T12:00:00Z' }) };
      now = second;      // it did arrive; only the reply was lost
      return 'lost';
    },
  });
  store.start();
  await tick();
  await store.resume('run1', 'authors.csv');
  await tick(5_000);
  now = { ...second, state: 'failed' };
  await tick(5_000);
  await store.resume('run1', 'authors.csv');
  const keys = s.to(RESUME).map((c) => c.key);
  expect(keys[0]).not.toBe(keys[1]);
  expect(store.getSnapshot().jobs[0]?.id).toBe('j3');
});

it('keeps one line for each search, the newest', () => {
  const later = job({ id: 'j2', created_at: '2026-12-25T11:00:00Z' });
  expect(mergeJobs([], [job(), later]).jobs.map((j) => j.id)).toEqual(['j2']);
  const gone = mergeJobs([job()], []);
  expect(gone.vanished).toHaveLength(1);      // unfinished and no longer listed: look it up
  expect(mergeJobs([ended], []).vanished).toHaveLength(0);
});
