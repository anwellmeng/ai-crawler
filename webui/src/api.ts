// The service's JSON API. Every change carries the header the service asks for.

/** The shared do-not-email list. An entry is an address or `@domain`; unless `shown`, addresses are partly hidden. */
export interface BlockEntry extends By { entry: string; domain: boolean }
export interface BlockChange extends By { change: 'added' | 'removed'; count: number; entries: string[] }
export interface BlockList {
  addresses: number;
  domains: number;
  shown: boolean;
  entries: BlockEntry[];
  history: BlockChange[];
}
export interface BlocksPreview {
  file_name: string;
  addresses: number;
  domains: number;
  already: number;
  shared: string[];
  examples: string[];
  stamp: string;
}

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
/** Who did something to the shared library, and when. */
export interface By { by: string | null; you: boolean; at: string }
export interface RemovedAward extends By { id: string; name: string; site: string; version: number; restore: number }
export interface Awards { awards: Award[]; problems: { id: string; message: string }[]; removed?: RemovedAward[] }

export interface AwardVersion extends By {
  version: number;
  change: 'start pages' | 'added' | 'imported' | 'edited' | 'restored' | 'removed';
  /** No definition of its own: the award was removed, or went back to the built-in one. */
  removed: boolean;
  name: string | null;
  editions: number | null;
  current: boolean;
  usable: boolean;
}
export interface AwardVersions { id: string; version: number; built_in: boolean; versions: AwardVersion[] }

export type ImportChoice = 'save' | 'replace' | 'keep_both';
export interface Differences {
  only_in_file: string[];
  only_here: string[];
  in_both: string[];
  recipe_same: boolean;
  name_same: boolean;
  start_pages_kept: boolean;
}
export interface ImportPreview {
  award: { id: string; name: string; site: string; editions: number; first_labels: string[]; input: boolean };
  case: 'new' | 'same_builtin' | 'same_local' | 'differs_builtin' | 'differs_local';
  choices: ImportChoice[];
  stamp: string;
  version: number;
  removed: By | null;
  last_change: By | null;
  comparison: Differences | null;
  copy: { id: string; name: string } | null;
}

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
  phase: 'crawl' | 'analyze' | 'rescan' | 'discover' | null;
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
/** Reading a new award's site. One job of a discovery; it belongs to no run. */
export interface DiscoverJob extends JobBase {
  kind: 'discover';
  discovery_id: string;
  run_id: null;
  step: null;
  title: string;
  pages: number;
  outcome: 'question' | 'result' | 'nothing' | null;
}
export type Job = SearchJob | CollectJob | DiscoverJob;

export type DiscoveryState = 'working' | 'question' | 'result' | 'failed' | 'stopped';
export interface DiscoveryRow {
  id: string;
  name: string;
  url: string;
  state: DiscoveryState;
  updated_at: string;
  job: DiscoverJob | null;
}
export interface PageLink { url: string; text: string; label: string; context: string }
export interface QuestionPage { page: string; title: string; links: PageLink[] }
export type Question =
  | { id: string; kind: 'extract'; text: string; pages: QuestionPage[] }
  | { id: string; kind: 'structure'; text: string; page: string; title: string;
      links: { url: string; text: string; in_chrome_region: boolean }[] };
export interface Conflict { page: string; problem: string }
export interface Change { page: string; status: 'new' | 'changed' | 'removed' | 'unchanged'; old: string | null; new: string | null }
export interface DiscoveryResult {
  ready: boolean;
  /** null: no usable way to read the site, so nothing to correct or save. */
  per_page: 'one' | 'many' | null;
  rule: string;
  confidence: string;
  sample: {
    rows: { page: string; website: string }[];
    total: number;
    pages_fetched: number;
    failed: number;
    no_match: number;
    ambiguous: number;
    publishers: { link: string; page: string; reason: string }[];
  };
  pages: (QuestionPage & { current: string | null })[];
  findings: { step: string; choice: string; evidence: string; confidence: string }[];
  unsettled: { step: string; message: string; detail: string }[];
  changes: Change[];
  conflicts: Conflict[];
  unchecked: string[];
  warnings: string[];
  reason: string;
  labels_used: number;
}
export interface Discovery extends DiscoveryRow {
  revision: number;
  error: string | null;
  created_at: string;
  question: Question | null;
  result: DiscoveryResult | null;
  /** A check that found no rule; the result is the one from before it. */
  check: { reason: string; conflicts: Conflict[]; unchecked: string[]; warnings: string[]; labels_used: number } | null;
}
export type AnswerBody = { question_id: string; picks: Record<string, number> | null; index: number | null };
/** For each corrected page: the author's link or null (none), or for a listing which of its links are authors. */
export type Labels = Record<string, string | null | Record<string, boolean>>;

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
  /** Its homepage turned our server away. */
  refused: boolean;
  /** It was tried and no result came of it. */
  failed: boolean;
  retryable: boolean;
  refreshing: boolean;
  refresh_error: string | null;
}
/** One address that may be emailed, on every website that has it. */
export interface Recipient {
  address: string;
  type: 'author' | 'rep';
  publisher_possible: boolean;
  sites: string[];
  excluded: boolean;
  selected_by_default: boolean;
  free_mail: boolean;
  /** In a file before; no date when it wasn't one of yours. */
  previously_exported: { date: string | null } | null;
}
export interface Results {
  run: Run;
  unchecked_domains: number;
  websites: Website[];
  recipients: Recipient[];
  /** How many websites Retry and Refresh all would queue now. */
  actions: { retry: number; refresh: number };
  counts: { recipients?: { eligible: number; authors?: number; reps?: number } };
}
export type PassAction = 'retry' | 'refresh';
export interface PassPreview {
  /** Visited or sent to Claude; the estimate covers only these. */
  websites: number;
  /** Only take a newer result already stored: free. */
  updated: number;
  estimate: { per_site: number | null; low: number | null; high: number | null; low_each: number | null; high_each: number | null };
}
export interface Download { blob: Blob; name: string }

/** What saving the mailing list would write. */
export interface ExportPreview {
  id: string;
  file_name: string;
  total: number;
  authors: number;
  reps: number;
  publisher_possible: number;
  /** How many of them were exported before. */
  again: number;
  not_included: { excluded: number; exported_before: number; unticked: number };
  blocked: { listed?: number; dead?: number; unverified?: number; repeat?: number };
}
/** A mailing list that was made; `available` while its file can still be downloaded. */
export interface ExportFile {
  id: string;
  file_name: string;
  written: number;
  created_at: string;
  available: boolean;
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

/** Capitalised, unless it begins with the name of the file just sent: that stays
 * as the person has it. The service drops leading dots and may cut a long name. */
function sentence(text: string, sent?: string): string {
  const name = sent ? decodeURIComponent(sent).replace(/^[.\s]+/, '').slice(0, 40) : '';
  // Nor when it begins with a web domain or an address.
  if (/^[^\s,:]*[.@][\w-]/.test(text)) return text;
  return name && text.startsWith(name) ? text : text.charAt(0).toUpperCase() + text.slice(1);
}

async function request<T>(method: string, path: string, options: {
  json?: unknown; body?: Blob; headers?: Record<string, string>; timeout?: number; file?: boolean;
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
    if (options.file && reply.ok) {
      data = { blob: await reply.blob(), name: fileName(reply.headers.get('Content-Disposition')) };
    } else if (reply.status !== 204) {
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
    throw new ApiError(reply.status, sentence(text, headers['X-File-Name']), data);
  }
  return data as T;
}

function fileName(disposition: string | null): string {
  const encoded = /filename\*=UTF-8''([^;]+)/i.exec(disposition ?? '')?.[1];
  try {
    if (encoded) return decodeURIComponent(encoded);
  } catch { /* fall back to the plain name */ }
  return /filename="([^"]*)"/i.exec(disposition ?? '')?.[1] || 'websites.csv';
}

const id = encodeURIComponent;
const keyed = (key: string) => ({ 'Idempotency-Key': key });
const sending = (file: File) => ({
  body: file,
  headers: { 'Content-Type': 'application/octet-stream', 'X-File-Name': encodeURIComponent(file.name) },
  timeout: UPLOAD_TIMEOUT_MS,
});
/** A plain link: the browser downloads it. */
export const awardFileHref = (award: string) => `/api/awards/${id(award)}/file`;

export const api = {
  me: () => request<Me>('GET', '/api/me'),
  logout: () => request<null>('POST', '/auth/logout'),
  settings: () => request<Settings>('GET', '/api/settings'),
  saveSettings: (settings: Settings) => request<Settings>('PUT', '/api/settings', { json: settings }),
  key: () => request<KeyStatus>('GET', '/api/key'),
  saveKey: (key: string) => request<KeyStatus>('PUT', '/api/key', { json: { key } }),
  removeKey: () => request<KeyStatus>('DELETE', '/api/key'),

  blocks: (show = false) => request<BlockList>('GET', show ? '/api/blocks?show=1' : '/api/blocks'),
  addBlocks: (text: string) =>
    request<{ added: string[]; already: number; list: BlockList }>('POST', '/api/blocks', { json: { text } }),
  removeBlocks: (entries: string[]) =>
    request<{ removed: string[]; covered: string[]; list: BlockList }>('POST', '/api/blocks/remove', { json: { entries } }),
  previewBlocks: (file: File) => request<BlocksPreview>('POST', '/api/blocks/import', sending(file)),
  importBlocks: (file: File, stamp: string) =>
    request<{ added: number; list: BlockList }>('POST', `/api/blocks/import?${new URLSearchParams({ stamp })}`, sending(file)),

  reviews: () => request<{ reviews: ReviewRow[] }>('GET', '/api/reviews'),
  review: (review: string) => request<Review>('GET', `/api/reviews/${id(review)}`),
  upload: (file: File) => request<Review>('POST', '/api/reviews', sending(file)),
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
  awardVersions: (award: string) => request<AwardVersions>('GET', `/api/awards/${id(award)}/versions`),
  restoreAward: (award: string, version: number, to: number) =>
    request<Award>('POST', `/api/awards/${id(award)}/restore`, { json: { version, to } }),
  removeAward: (award: string, version: number) =>
    request<{ removed: RemovedAward }>('POST', `/api/awards/${id(award)}/remove`, { json: { version } }),
  previewImport: (file: File) => request<ImportPreview>('POST', '/api/awards/import', sending(file)),
  importAward: (file: File, choice: ImportChoice, stamp: string) =>
    request<{ award: Award }>('POST', `/api/awards/import?${new URLSearchParams({ choice, stamp })}`, sending(file)),
  collection: (job: string) => request<Collection>('GET', `/api/collections/${id(job)}`),

  discoveries: () => request<{ discoveries: DiscoveryRow[] }>('GET', '/api/discoveries'),
  discovery: (discovery: string) => request<Discovery>('GET', `/api/discoveries/${id(discovery)}`),
  addAward: (body: { url: string; name: string }, key: string) =>
    request<Discovery>('POST', '/api/discoveries', { json: body, headers: keyed(key) }),
  answer: (discovery: string, body: AnswerBody, key: string) =>
    request<Discovery>('POST', `/api/discoveries/${id(discovery)}/answer`, { json: body, headers: keyed(key) }),
  checkCorrections: (discovery: string, body: { revision: number; labels: Labels }, key: string) =>
    request<Discovery>('POST', `/api/discoveries/${id(discovery)}/check`, { json: body, headers: keyed(key) }),
  readAgain: (discovery: string, key: string) =>
    request<Discovery>('POST', `/api/discoveries/${id(discovery)}/again`, { headers: keyed(key) }),
  saveAward: (discovery: string, revision: number) =>
    request<{ award: Award }>('POST', `/api/discoveries/${id(discovery)}/save`, { json: { revision } }),
  discardDiscovery: (discovery: string) => request<null>('DELETE', `/api/discoveries/${id(discovery)}`),

  runs: (limit = 20) => request<{ runs: Run[] }>('GET', `/api/runs?limit=${limit}`),
  run: (run: string) => request<Run>('GET', `/api/runs/${id(run)}`),
  rename: (run: string, name: string | null) => request<Run>('PATCH', `/api/runs/${id(run)}`, { json: { name } }),
  results: (run: string) => request<Results>('GET', `/api/runs/${id(run)}/results`, { timeout: UPLOAD_TIMEOUT_MS }),
  exclude: (run: string, addresses: string[], excluded: boolean) =>
    request<{ changed: number }>('POST', `/api/runs/${id(run)}/exclusions`, { json: { addresses, excluded } }),
  passPreview: (run: string, action: PassAction, urls: string[] | null) =>
    request<PassPreview>('POST', `/api/runs/${id(run)}/pass-preview`, { json: { action, urls }, timeout: UPLOAD_TIMEOUT_MS }),
  pass: (run: string, action: PassAction, urls: string[] | null, key: string) =>
    request<SearchJob>('POST', `/api/runs/${id(run)}/${action}`, { json: { urls }, headers: keyed(key), timeout: UPLOAD_TIMEOUT_MS }),
  refusedFile: (run: string) =>
    request<Download>('GET', `/api/runs/${id(run)}/refused.csv`, { file: true, timeout: UPLOAD_TIMEOUT_MS }),
  previewExport: (run: string, selection: string[]) =>
    request<ExportPreview>('POST', `/api/runs/${id(run)}/export-preview`, { json: { selection }, timeout: UPLOAD_TIMEOUT_MS }),
  /** `checking`: mail domains are still being looked up; ask again with the same preview. */
  confirmExport: (preview: string) =>
    request<ExportFile | { checking: number }>('POST', '/api/exports', { json: { preview }, timeout: UPLOAD_TIMEOUT_MS }),
  exportFile: (file: string) =>
    request<Download>('GET', `/api/exports/${id(file)}/file`, { file: true, timeout: UPLOAD_TIMEOUT_MS }),
  exports: (run: string) => request<{ exports: ExportFile[] }>('GET', `/api/runs/${id(run)}/exports`),
  reportFile: (run: string) =>
    request<Download>('GET', `/api/runs/${id(run)}/report.csv`, { file: true, timeout: UPLOAD_TIMEOUT_MS }),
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
