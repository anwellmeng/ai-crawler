import type { SearchJob, Review, Run } from '../src/api';

export const review = (change: Partial<Review> = {}): Review => ({
  id: 'r1', file_name: 'authors.csv', created_at: '2026-12-25T10:00:00Z', stamp: 's1', total: 10,
  counts: { new: 10, reuse: 0, outdated: 0, retry: 0 }, outdated: [], charge_unknown: [], unusable: [], unusable_count: 0,
  blocked: 0, repeated: 0, reuse_days: 180, estimate: { per_site: 0.01, low_each: 0.005, high_each: 0.02 },
  key: { configured: true, state: 'active' }, ...change,
});

export const job = (change: Partial<SearchJob> = {}): SearchJob => ({
  id: 'j1', run_id: 'run1', kind: 'search', state: 'running', phase: 'crawl', position: null, stopping: false,
  sites: { done: 0, total: 10 }, progress: { done: 0, total: 10 }, charge_unknown: 0, error: null,
  created_at: '2026-12-25T10:00:00Z', started_at: null, ended_at: null, starting: false, step: 1, cost: 0,
  file_name: 'authors.csv', name: null, ...change,
});

export const run = (change: Partial<Run> = {}): Run => ({
  id: 'run1', file_name: 'authors.csv', name: null, state: 'running', created_at: '2026-12-25T10:00:00Z',
  started_at: null, ended_at: null, websites: 10, cost: 0, error: null, job: job(), ...change,
});

type Reply = { status?: number; body?: unknown } | 'lost' | 'never';
export interface Call { method: string; path: string; body: unknown; key: string | null }

/** A stand-in for the service: answers by "METHOD path", and keeps what it was asked. */
export function service(answers: Record<string, Reply | ((call: Call, n: number) => Reply | Promise<Reply>)>) {
  const calls: Call[] = [];
  const counts = new Map<string, number>();
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    const headers = new Headers(init?.headers);
    const call: Call = {
      method: init?.method ?? 'GET', path,
      body: typeof init?.body === 'string' ? JSON.parse(init.body) : init?.body, key: headers.get('Idempotency-Key'),
    };
    calls.push(call);
    const name = `${call.method} ${path.split('?')[0]}`;
    const n = (counts.get(name) ?? 0) + 1;
    counts.set(name, n);
    const answer = answers[name];
    const reply: Reply = typeof answer === 'function' ? await answer(call, n) : answer ?? { status: 404, body: { detail: 'not found' } };
    if (reply === 'lost') throw new TypeError('network');
    if (reply === 'never') return new Promise<Response>(() => {});
    const status = reply.status ?? 200;
    return new Response(status === 204 ? null : JSON.stringify(reply.body ?? null), { status });
  }) as typeof fetch;
  return { calls, to: (name: string) => calls.filter((c) => `${c.method} ${c.path.split('?')[0]}` === name) };
}
