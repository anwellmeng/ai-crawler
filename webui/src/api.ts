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
  /** Only for a list made from collected awards. */
  source?: ReviewSource | null;
}

export type EditionState = 'waiting' | 'running' | 'complete' | 'partial' | 'failed' | 'stopped';
export interface ReviewSource {
  awards: {
    id: string;
    name: string;
    editions: { key: string; label: string; state: EditionState; failed_pages: number | null; sites: number }[];
  }[];
}

export interface AwardEdition {
  key: string;
  label: string;
  complete: { date: string | null; sites: number } | null;
  attempt: { state: EditionState; date: string | null; sites: number | null; failed_pages: number | null; error: string | null } | null;
}
export interface Award {
  id: string;
  name: string;
  site: string;
  origin: 'built in' | 'copy' | 'added';
  version: number;
  built_in_changed: boolean;
  verified: string | null;
  input: boolean;
  needs_start_pages: boolean;
  editions: AwardEdition[];
  saved: { job: string; date: string; sites: number; editions: number } | null;
}
export interface Awards { awards: Award[]; problems: { id: string; message: string }[] }

export interface CollectChoice { id: string; version: number; mode: 'all' | 'new' | 'custom'; editions: string[] }
export interface CollectBody { awards: CollectChoice[]; sample: boolean }
export type ReviewBody = { awards: { id: string; editions: null }[] } | { job: string; award?: string };

export interface CollectedEdition {
  key: string;
  label: string;
  state: EditionState;
  sites: number | null;
  failed_pages: number | null;
  refused_pages: number | null;
  limited: unknown;
  error: string | null;
  started: boolean;
}
export interface PastCollection {
  job: string;
  date: string;
  sample: boolean;
  websites: number;
  editions: CollectedEdition[];
}
export interface Collection {
  job: CollectJob;
  sample: boolean;
  websites: number;
  counts: Record<EditionState, number>;
  awards: { id: string; name: string; websites: number; editions: CollectedEdition[] }[];
  pairs: { url: string; source: string }[];
  chosen: CollectChoice[];
}

export type JobState = 'queued' | 'running' | 'waiting' | 'stopping' | 'done' | 'stopped' | 'failed';
interface JobBase {
  id: string;
  state: JobState;
  phase: 'crawl' | 'analyze' | 'rescan' | null;
  position: number | null;
  stopping: boolean;
  charge_unknown: number;
  error: string | null;
  created_at: string;
  started_at: string | null;
  ended_at: string | null;
  starting: boolean;
  cost: number;
}
/** Finding contacts: one job of a run. */
export interface SearchJob extends JobBase {
  kind: 'search';
  run_id: string;
  sites: { done: number; total: number };
  progress: { done: number; total: number };
  step: 1 | 2 | 3 | 4 | null;
  file_name: string;
  name: string | null;
}
/** Collecting editions of awards. It belongs to no run. */
export interface CollectJob extends JobBase {
  kind: 'collect';
  run_id: null;
  step: null;
  title: string;
  sample: boolean;
  editions: { done: number; total: number; complete: number; partial: number; failed: number; stopped: number };
  current: { award: string; label: string; pages: number } | null;
  websites: number;
}
export type Job = SearchJob | CollectJob;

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
  job: SearchJob | null;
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
    request<{ run_id: string; job: SearchJob }>('POST', `/api/reviews/${id(review)}/start`, { json: body, headers: keyed(key) }),

  awards: () => request<Awards>('GET', '/api/awards'),
  collect: (body: CollectBody, key: string) =>
    request<CollectJob>('POST', '/api/awards/collect', { json: body, headers: keyed(key) }),
  reviewAwards: (body: ReviewBody) =>
    request<Review>('POST', '/api/awards/review', { json: body, timeout: UPLOAD_TIMEOUT_MS }),
  awardCollections: (award: string) =>
    request<{ collections: PastCollection[] }>('GET', `/api/awards/${id(award)}/collections`),
  startPages: (award: string, version: number, text: string) =>
    request<Award>('POST', `/api/awards/${id(award)}/start-pages`, { json: { version, text } }),
  collection: (job: string) => request<Collection>('GET', `/api/collections/${id(job)}`),

  runs: (limit = 20) => request<{ runs: Run[] }>('GET', `/api/runs?limit=${limit}`),
  run: (run: string) => request<Run>('GET', `/api/runs/${id(run)}`),
  rename: (run: string, name: string | null) => request<Run>('PATCH', `/api/runs/${id(run)}`, { json: { name } }),
  results: (run: string) => request<Results>('GET', `/api/runs/${id(run)}/results`, { timeout: UPLOAD_TIMEOUT_MS }),
  jobs: () => request<{ jobs: Job[] }>('GET', '/api/jobs?active=1'),
  stop: (job: string) => request<Job>('POST', `/api/jobs/${id(job)}/stop`),
  resume: (run: string, key: string) => request<SearchJob>('POST', `/api/runs/${id(run)}/resume`, { headers: keyed(key) }),
  retryCharged: (run: string, key: string) =>
    request<SearchJob>('POST', `/api/runs/${id(run)}/retry-charged`, { headers: keyed(key) }),
};

export function newKey(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}
