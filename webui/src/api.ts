// The service's JSON API. Every change carries the header the service asks for.

export interface Me { name: string | null; email: string }
export interface Settings { reuse_days: number; time_zone: string }
export interface KeyStatus { configured: boolean; state: 'active' | 'rejected' | null; set_at?: string | null }

export interface Unusable { line: number; text: string }
export interface ReviewRow { id: string; file_name: string; created_at: string; total: number }
export interface Review {
  id: string;
  file_name: string;
  created_at: string;
  stamp: string;
  total: number;
  counts: { new: number; reuse: number; outdated: number; retry: number };
  outdated: { url: string; age_days: number | null }[];
  charge_unknown: string[];
  unusable: Unusable[];
  unusable_count: number;
  blocked: number;
  repeated: number;
  reuse_days: number;
  estimate: { per_site: number | null; low_each: number | null; high_each: number | null };
  key: { configured: boolean; state: 'active' | 'rejected' | null };
}

export type JobState = 'queued' | 'running' | 'waiting' | 'stopping' | 'done' | 'stopped' | 'failed';
export interface Job {
  id: string;
  run_id: string;
  kind: string;
  state: JobState;
  phase: 'crawl' | 'analyze' | 'rescan' | null;
  position: number | null;
  stopping: boolean;
  sites: { done: number; total: number };
  progress: { done: number; total: number };
  charge_unknown: number;
  error: string | null;
  created_at: string;
  started_at: string | null;
  ended_at: string | null;
  starting: boolean;
  step: 1 | 2 | 3 | 4 | null;
  cost: number;
  file_name: string;
  name: string | null;
}

export interface Run {
  id: string;
  file_name: string;
  name: string | null;
  state: 'new' | 'running' | 'stopped' | 'finished' | 'failed';
  created_at: string;
  started_at: string | null;
  ended_at: string | null;
  websites: number;
  cost: number;
  error: string | null;
  job: Job | null;
}

export interface Address {
  address: string;
  type: string;
  state: 'eligible' | 'listed' | 'dead' | 'unverified' | 'repeat';
  page: string | null;
}
export interface Website {
  url: string;
  status: string;
  note: string;
  checked_on: string | null;
  addresses: Address[];
  contact_links: string[];
  sources: { source_url: string; source_award: string }[];
}
export interface Results {
  run: Run;
  unchecked_domains: number;
  websites: Website[];
  counts: { recipients?: { eligible: number; authors?: number; reps?: number } };
}

export interface StartBody { seen: string; refresh: 'none' | 'all' | string[]; ask_again: boolean | null }

export class ApiError extends Error {
  /** status 0: no reply at all, so the change may or may not have happened. */
  constructor(readonly status: number, message: string, readonly data: unknown = null) {
    super(message);
  }
  /** The service may not have answered: retry with the same Idempotency-Key. */
  get lost(): boolean { return this.status === 0 || this.status >= 500; }
}

let unauthorized: () => void = () => {};
export function onUnauthorized(handler: () => void): void { unauthorized = handler; }

const TIMEOUT_MS = 30_000;
const UPLOAD_TIMEOUT_MS = 120_000;

async function request<T>(method: string, path: string, options: {
  json?: unknown; body?: Blob; headers?: Record<string, string>; timeout?: number;
} = {}): Promise<T> {
  const headers: Record<string, string> = { ...options.headers };
  if (method !== 'GET') headers['X-Requested-With'] = 'author-crawler';
  let body: BodyInit | undefined = options.body;
  if (options.json !== undefined) {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(options.json);
  }
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), options.timeout ?? TIMEOUT_MS);
  let reply: Response;
  let data: unknown = null;
  try {
    reply = await fetch(path, { method, headers, body, signal: abort.signal, credentials: 'same-origin' });
    if (reply.status !== 204) {
      try {
        data = await reply.json();
      } catch {
        if (reply.ok) throw new Error('unreadable reply');
      }
    }
  } catch {
    throw new ApiError(0, "Couldn't reach Author Crawler. Check your connection and try again.");
  } finally {
    clearTimeout(timer);
  }
  if (reply.status === 401) unauthorized();
  if (!reply.ok) {
    const detail = (data as { detail?: unknown } | null)?.detail;
    const text = typeof detail === 'string' ? detail : 'Something went wrong. Try again.';
    throw new ApiError(reply.status, text.charAt(0).toUpperCase() + text.slice(1), data);
  }
  return data as T;
}

const id = encodeURIComponent;
const keyed = (key: string) => ({ 'Idempotency-Key': key });

export const api = {
  me: () => request<Me>('GET', '/api/me'),
  logout: () => request<null>('POST', '/auth/logout'),
  settings: () => request<Settings>('GET', '/api/settings'),
  saveSettings: (settings: Settings) => request<Settings>('PUT', '/api/settings', { json: settings }),
  key: () => request<KeyStatus>('GET', '/api/key'),
  saveKey: (key: string) => request<KeyStatus>('PUT', '/api/key', { json: { key } }),
  removeKey: () => request<KeyStatus>('DELETE', '/api/key'),

  reviews: () => request<{ reviews: ReviewRow[] }>('GET', '/api/reviews'),
  review: (review: string) => request<Review>('GET', `/api/reviews/${id(review)}`),
  upload: (file: File) => request<Review>('POST', '/api/reviews', {
    body: file,
    headers: { 'Content-Type': 'application/octet-stream', 'X-File-Name': encodeURIComponent(file.name) },
    timeout: UPLOAD_TIMEOUT_MS,
  }),
  cancelReview: (review: string) => request<null>('DELETE', `/api/reviews/${id(review)}`),
  startReview: (review: string, body: StartBody, key: string) =>
    request<{ run_id: string; job: Job }>('POST', `/api/reviews/${id(review)}/start`, { json: body, headers: keyed(key) }),

  runs: (limit = 20) => request<{ runs: Run[] }>('GET', `/api/runs?limit=${limit}`),
  run: (run: string) => request<Run>('GET', `/api/runs/${id(run)}`),
  rename: (run: string, name: string | null) => request<Run>('PATCH', `/api/runs/${id(run)}`, { json: { name } }),
  results: (run: string) => request<Results>('GET', `/api/runs/${id(run)}/results`, { timeout: UPLOAD_TIMEOUT_MS }),
  jobs: () => request<{ jobs: Job[] }>('GET', '/api/jobs?active=1'),
  stop: (job: string) => request<Job>('POST', `/api/jobs/${id(job)}/stop`),
  resume: (run: string, key: string) => request<Job>('POST', `/api/runs/${id(run)}/resume`, { headers: keyed(key) }),
  retryCharged: (run: string, key: string) =>
    request<Job>('POST', `/api/runs/${id(run)}/retry-charged`, { headers: keyed(key) }),
};

export function newKey(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}
