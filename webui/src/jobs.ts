// The person's unfinished searches and collections: one place that asks the service about them.
import { api, ApiError, newKey, type Job, type SearchJob } from './api';
import { describeJob, ended, jobName } from './words';

export const POLL_MS = 5_000;
export const MAX_DELAY_MS = 60_000;
const LOST_AFTER = 3;
const DISMISSED = 'ac.dismissed';

export const delayAfter = (failures: number) => Math.min(MAX_DELAY_MS, POLL_MS * 2 ** Math.max(0, failures - 1));

/** What a job is about: the run for a search, the award being added for a discovery, the job itself for a collection. */
export const subject = (job: Job): string =>
  (job.kind === 'search' ? job.run_id : job.kind === 'discover' ? job.discovery_id : job.id);

/** Keep the latest job of each run and of each discovery, and every collection. An ended one stays until dismissed, even when
 * the service stops listing it; an unfinished one that vanished must be looked up. */
export function mergeJobs(previous: Job[], incoming: Job[]): { jobs: Job[]; vanished: Job[] } {
  const latest = new Map<string, Job>();
  for (const job of incoming) {
    const other = latest.get(subject(job));
    if (!other || job.created_at >= other.created_at) latest.set(subject(job), job);
  }
  const vanished: Job[] = [];
  for (const job of previous) {
    if (latest.has(subject(job))) continue;
    latest.set(subject(job), job);
    if (!ended(job)) vanished.push(job);
  }
  const jobs = [...latest.values()].sort((a, b) => a.created_at.localeCompare(b.created_at));
  return { jobs, vanished };
}

/** A search or collection that was asked for and has no job yet. */
export interface Pending { key: string; name: string }

export interface JobsSnapshot {
  jobs: Job[];
  dismissed: string[];
  pending: Pending[];
  stopping: string[];
  errors: Record<string, string>;
  lost: boolean;
  /** Goes up when a job appears or changes state, so lists know to reload. */
  version: number;
  announcement: string;
}

function readDismissed(): string[] {
  try {
    const saved: unknown = JSON.parse(sessionStorage.getItem(DISMISSED) ?? '[]');
    return Array.isArray(saved) ? saved.filter((x): x is string => typeof x === 'string') : [];
  } catch {
    return [];
  }
}

export class JobStore {
  private state: JobsSnapshot = {
    jobs: [], dismissed: readDismissed(), pending: [], stopping: [], errors: {}, lost: false,
    version: 0, announcement: '',
  };
  private listeners = new Set<() => void>();
  /** Kept after a lost reply, until a job newer than `after` shows it arrived. */
  private keys = new Map<string, { runId: string; key: string; after: string }>();
  private timer: ReturnType<typeof setTimeout> | undefined;
  private inFlight = false;
  private again = false;
  /** Goes up on every action: a reply asked for before it is out of date. */
  private epoch = 0;
  private failures = 0;
  private loaded = false;
  private disposed = false;

  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };
  getSnapshot = () => this.state;

  start(): void {
    this.disposed = false;
    document.addEventListener('visibilitychange', this.onVisibility);
    window.addEventListener('online', this.poke);
    this.poke();
  }

  dispose(): void {
    this.disposed = true;
    clearTimeout(this.timer);
    document.removeEventListener('visibilitychange', this.onVisibility);
    window.removeEventListener('online', this.poke);
  }

  private onVisibility = () => {
    if (document.visibilityState === 'visible') this.poke();
    else clearTimeout(this.timer);
  };

  /** Ask now. Never two requests at once. */
  poke = (): void => {
    clearTimeout(this.timer);
    if (this.inFlight) this.again = true;
    else void this.poll();
  };

  private async poll(): Promise<void> {
    if (this.disposed || document.visibilityState === 'hidden') return;
    this.inFlight = true;
    const epoch = this.epoch;
    try {
      const { jobs } = await api.jobs();
      if (epoch !== this.epoch) this.again = true;
      else {
        this.failures = 0;
        this.loaded = true;
        const merged = mergeJobs(this.state.jobs, jobs);
        this.apply(merged.jobs, { lost: false });
        for (const job of merged.vanished) await this.lookUp(job, epoch);
      }
    } catch {
      this.failures += 1;
      // Said only while we really are trying again.
      if (this.failures >= LOST_AFTER && this.retrying()) this.set({ lost: true });
    } finally {
      this.inFlight = false;
      if (this.again) {
        this.again = false;
        this.poke();
      } else this.schedule();
    }
  }

  private async lookUp(job: Job, epoch: number): Promise<void> {
    try {
      const found = job.kind === 'collect' ? (await api.collection(job.id)).job
        : job.kind === 'discover' ? (await api.discovery(job.discovery_id)).job : (await api.run(job.run_id)).job;
      if (epoch === this.epoch && found) this.apply(mergeJobs(this.state.jobs, [found]).jobs);
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) {
        this.apply(this.state.jobs.filter((j) => j.id !== job.id));
      }
    }
  }

  private busy = () => this.state.jobs.some((job) => !ended(job));
  private retrying = () => this.busy() || !this.loaded;

  private schedule(): void {
    clearTimeout(this.timer);
    if (this.disposed || document.visibilityState === 'hidden') return;
    // An idle page asks nothing, so that it never wakes the database.
    if (this.failures && this.retrying()) this.timer = setTimeout(this.poke, delayAfter(this.failures));
    else if (!this.failures && this.busy()) this.timer = setTimeout(this.poke, POLL_MS);
  }

  private set(change: Partial<JobsSnapshot>): void {
    this.state = { ...this.state, ...change };
    this.listeners.forEach((listener) => listener());
  }

  private apply(jobs: Job[], change: Partial<JobsSnapshot> = {}): void {
    const before = new Map(this.state.jobs.map((job) => [job.id, job]));
    const said: string[] = [];
    let changed = jobs.length !== this.state.jobs.length;
    for (const job of jobs) {
      const old = before.get(job.id);
      if (old?.state !== job.state) changed = true;
      const headline = describeJob(job).headline.split(' · ')[0];
      const was = old && describeJob(old).headline.split(' · ')[0];
      // Nothing is announced for searches that were already there on arrival.
      if (old ? was !== headline : !ended(job) && this.state.version > 0) said.push(`${jobName(job)}: ${headline}`);
    }
    for (const [slot, kept] of this.keys) {
      if (jobs.some((job) => job.run_id === kept.runId && job.created_at > kept.after)) this.keys.delete(slot);
    }
    this.set({
      ...change, jobs,
      version: changed || !this.state.version ? this.state.version + 1 : this.state.version,
      announcement: said.length ? said.join('. ') : this.state.announcement,
    });
  }

  /** A job from the reply to something the person did. */
  adopt(job: Job): void {
    this.epoch += 1;
    let full = job;
    if (job.kind === 'search') {
      const old = this.state.jobs.find((j): j is SearchJob => j.kind === 'search' && j.run_id === job.run_id);
      full = {
        ...job, file_name: job.file_name ?? old?.file_name ?? '', name: job.name ?? old?.name ?? null,
        cost: job.cost ?? old?.cost ?? 0,
        starting: job.starting ?? false, step: job.step ?? null,
      };
    }
    this.apply(mergeJobs(this.state.jobs, [full]).jobs);
    this.poke();
  }

  /** An award that was saved or discarded: nothing more to say about it. */
  forget(discoveryId: string): void {
    this.epoch += 1;
    this.clearError(discoveryId);
    this.set({ jobs: this.state.jobs.filter((j) => subject(j) !== discoveryId) });
    this.poke();
  }

  addPending(key: string, name: string): void {
    this.set({
      pending: [...this.state.pending.filter((p) => p.key !== key), { key, name }],
      announcement: `${name}: Starting…`,
    });
  }

  removePending(key: string): void {
    this.set({ pending: this.state.pending.filter((p) => p.key !== key) });
  }

  private fail(about: string, error: unknown): void {
    const text = error instanceof Error ? error.message : 'Something went wrong.';
    this.set({ errors: { ...this.state.errors, [about]: text }, announcement: text });
  }

  private clearError(about: string): void {
    const errors = { ...this.state.errors };
    delete errors[about];
    this.set({ errors });
  }

  async stop(job: Job): Promise<void> {
    if (this.state.stopping.includes(job.id)) return;
    this.clearError(subject(job));
    this.set({ stopping: [...this.state.stopping, job.id], announcement: `${jobName(job)}: Stopping…` });
    try {
      this.adopt(await api.stop(job.id));
    } catch (error) {
      this.fail(subject(job), error);
      this.poke();
    } finally {
      this.set({ stopping: this.state.stopping.filter((x) => x !== job.id) });
    }
  }

  /** `shown` is the run's job on screen at the press, which this list may not hold. */
  resume(runId: string, name: string, shown?: SearchJob | null): Promise<void> {
    return this.queue('resume', runId, name, api.resume, shown);
  }

  retryCharged(runId: string, name: string, shown?: SearchJob | null): Promise<void> {
    return this.queue('retry', runId, name, api.retryCharged, shown);
  }

  private async queue(what: string, runId: string, name: string,
                      send: (run: string, key: string) => Promise<Job>, shown?: SearchJob | null): Promise<void> {
    if (this.state.pending.some((p) => p.key === runId)) return;
    const slot = `${what}:${runId}`;
    const listed = this.state.jobs.find((job) => job.run_id === runId);
    const known = new Set([shown?.id, listed?.id]);
    const newest = [shown?.created_at ?? '', listed?.created_at ?? ''].sort()[1];
    let kept = this.keys.get(slot);
    if (!kept || newest > kept.after) kept = { runId, key: newKey(), after: newest };
    this.keys.set(slot, kept);
    this.clearError(runId);
    this.addPending(runId, name);
    try {
      let job = await send(runId, kept.key);
      // The key's first use did arrive, and that job is already over: ask anew.
      if (ended(job) && known.has(job.id)) {
        kept = { ...kept, key: newKey() };
        this.keys.set(slot, kept);
        job = await send(runId, kept.key);
      }
      this.keys.delete(slot);
      this.removePending(runId);
      this.adopt(job);
    } catch (error) {
      // A lost reply keeps the key, so pressing again can't start a second one.
      if (!(error instanceof ApiError && error.lost)) this.keys.delete(slot);
      this.removePending(runId);
      this.fail(runId, error);
      this.poke();
    }
  }

  dismiss(jobId: string): void {
    const dismissed = [...this.state.dismissed, jobId].slice(-100);
    try {
      sessionStorage.setItem(DISMISSED, JSON.stringify(dismissed));
    } catch { /* private browsing: it comes back after a reload */ }
    this.set({ dismissed });
  }
}
