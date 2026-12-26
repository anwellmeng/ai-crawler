// What the page remembers while it is open. Nothing here is written to disk,
// and it is thrown away when the person signs out.
import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';
import { ApiError, type Me, type Review } from './api';
import { newAddingMemory, type AddingMemory } from './adding';
import { newAwardsMemory, type AwardsMemory } from './awards';
import { newBlocksMemory, type BlocksMemory } from './blocks';
import { JobStore } from './jobs';
import { newImportMemory, type ImportMemory } from './sharing';
import type { Choices } from './review';

export interface ReviewMemory { review?: Review; choices: Choices; attempted: boolean; key?: string; changed?: string }
export interface ResultsMemory { query: string; status: string; sort: string; shown: number; open: Set<string> }

export class Session {
  jobs = new JobStore();
  /** Where each tab was left. */
  tabs: Record<string, string> = {};
  scroll = new Map<string, number>();
  /** Set by a navigation, so the new page's heading takes the focus once. */
  focusHeading = false;
  data = new Map<string, unknown>();
  reviews = new Map<string, ReviewMemory>();
  results = new Map<string, ResultsMemory>();
  /** Reviews being started right now; checked at once, so a double click does nothing. */
  starting = new Set<string>();
  settingsDraft: { reuse?: string; zone?: string } = {};
  awards: AwardsMemory = newAwardsMemory();
  adding: AddingMemory = newAddingMemory();
  importing: ImportMemory = newImportMemory();
  /** The do-not-email list's own ticks: never the award library's. */
  blocks: BlocksMemory = newBlocksMemory();
  /** Goes up when something remembered changes after a reply, so that whichever
   * page is showing draws it, also one opened since the request was made. */
  private revision = 0;
  private watchers = new Set<() => void>();
  subscribe = (watcher: () => void) => {
    this.watchers.add(watcher);
    return () => { this.watchers.delete(watcher); };
  };
  getRevision = () => this.revision;
  changed = () => {
    this.revision += 1;
    this.watchers.forEach((watcher) => watcher());
  };
  constructor(readonly me: Me, readonly signOut: () => void) {}
}

export const SessionContext = createContext<Session | null>(null);

export function useSession(): Session {
  const session = useContext(SessionContext);
  if (!session) throw new Error('no session');
  return session;
}

/** Redraw when `session.changed()` is called. */
export function useMemoryChanges(): number {
  const session = useSession();
  return useSyncExternalStore(session.subscribe, session.getRevision);
}

export function useJobs() {
  const { jobs } = useSession();
  return useSyncExternalStore(jobs.subscribe, jobs.getSnapshot);
}

export interface Loaded<T> { data?: T; error?: ApiError; reload: () => void; set: (data: T) => void }

/** Show what was last seen at once, then fetch again. A late reply to an older
 * request is ignored. */
export function useLoad<T>(key: string, fetcher: () => Promise<T>, changes: unknown = 0): Loaded<T> {
  const session = useSession();
  const [, redraw] = useState(0);
  const [failed, setFailed] = useState<{ key: string; error: ApiError }>();
  const [round, setRound] = useState(0);
  const newest = useRef(0);
  const latest = useRef(fetcher);
  latest.current = fetcher;
  useEffect(() => {
    const mine = ++newest.current;
    latest.current().then((data) => {
      if (mine !== newest.current) return;
      session.data.set(key, data);
      setFailed(undefined);
      redraw((n) => n + 1);
    }, (error: unknown) => {
      if (mine !== newest.current || !(error instanceof ApiError)) return;
      if (error.status === 404) session.data.delete(key);
      setFailed({ key, error });
    });
    return () => { newest.current += 1; };
  }, [key, changes, round, session]);
  const reload = useCallback(() => setRound((n) => n + 1), []);
  const set = useCallback((data: T) => {
    newest.current += 1;
    session.data.set(key, data);
    redraw((n) => n + 1);
  }, [key, session]);
  return { data: session.data.get(key) as T | undefined, error: failed?.key === key ? failed.error : undefined, reload, set };
}

/** Put the page back where it was, once there is something to scroll. */
export function useRestoreScroll(ready: boolean): void {
  const session = useSession();
  const done = useRef(false);
  useLayoutEffect(() => {
    if (!ready || done.current) return;
    done.current = true;
    window.scrollTo(0, session.scroll.get(location.hash) ?? 0);
  }, [ready, session]);
}
