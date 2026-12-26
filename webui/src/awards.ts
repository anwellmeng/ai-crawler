// What a person chooses in the Award library. No React here.
import type { Award, Awards, CollectBody, CollectChoice, RemovedAward } from './api';

export const MAX_AWARDS = 20;

/** Memory only: gone at sign-out. */
export interface AwardsMemory {
  /** Ticked in the list, to combine. Only the person changes it. */
  selected: Set<string>;
  /** The awards whose editions are being chosen. */
  plan: string[];
  /** Ticked editions of each award; absent until first shown. */
  ticks: Map<string, Set<string>>;
  /** Awards whose Details are open. */
  open: Set<string>;
  /** Groups a person opened or closed. */
  groups: Map<string, boolean>;
  /** Winners pages typed and not yet saved, and what was said about them. */
  pages: Map<string, string>;
  pageNotes: Map<string, { bad: boolean; text: string }>;
  /** A line for the list page. */
  notice: string;
  /** What was said about the last thing pressed, and on which page. */
  note?: { at: string; text: string; caution?: boolean };
  /** Kept after a lost reply; only for exactly the same request. */
  key?: { body: string; key: string };
  /** The version each planned award had when its editions were last shown. */
  shown: Map<string, number>;
  /** Awards a person has been told were changed, as they are now. */
  seen: Map<string, Award>;
  /** Names of awards that have been listed, to say which one went. */
  names: Map<string, string>;
  /** Awards that are no longer in the library. */
  gone: Set<string>;
  /** Said about awards that went while they were in use, until the next step. */
  dropped: string[];
  /** Goes up after a change to the library, so that lists are asked for again. */
  round: number;
  /** Awards whose history is open. */
  history: Set<string>;
  /** The question being asked: `restore:ID:VERSION` or `remove:ID`. */
  asking: string;
  /** What was said about the last change to one award. */
  said?: { id: string; bad: boolean; text: string };
  removedOpen: boolean;
  removedPast: Set<string>;
  /** What should take the focus when it is next drawn. */
  focus: string;
}

export const newAwardsMemory = (): AwardsMemory => ({
  selected: new Set(), plan: [], ticks: new Map(), open: new Set(), groups: new Map(), pages: new Map(),
  pageNotes: new Map(), notice: '', shown: new Map(), seen: new Map(), names: new Map(), gone: new Set(), dropped: [],
  round: 0, history: new Set(), asking: '', removedOpen: false, removedPast: new Set(), focus: '',
});

/** Take an award out of everything a person has chosen or opened. Typed pages stay. */
export function forget(memory: AwardsMemory, id: string): void {
  memory.selected.delete(id);
  memory.plan = memory.plan.filter((other) => other !== id);
  memory.ticks.delete(id);
  memory.shown.delete(id);
  memory.seen.delete(id);
  memory.open.delete(id);
  memory.history.delete(id);
  memory.pageNotes.delete(id);
  memory.gone.add(id);
}

/** Somebody else took these out of the library: drop each, and say so. */
export function drop(memory: AwardsMemory, ids: string[], listing?: Awards): void {
  for (const id of ids) {
    const name = memory.names.get(id) ?? listing?.removed?.find((entry) => entry.id === id)?.name ?? 'An award';
    const text = listing?.problems.some((p) => p.id === id)
      ? `${name} can’t be read any more.` : `${name} was removed from the library by somebody.`;
    forget(memory, id);
    if (!memory.dropped.includes(text)) memory.dropped.push(text);
  }
}

/** Bring what is remembered up to a list just shown. True if something went. */
export function settle(memory: AwardsMemory, listing: Awards): boolean {
  const here = new Set(listing.awards.map((a) => a.id));
  for (const award of listing.awards) {
    memory.names.set(award.id, award.name);
    memory.gone.delete(award.id);
  }
  const gone = [...new Set([...memory.selected, ...memory.plan, ...memory.open])].filter((id) => !here.has(id));
  drop(memory, gone, listing);
  return gone.length > 0;
}

export const shortSite = (site: string) => site.replace(/^https?:\/\//i, '').replace(/^www\./i, '').split('/')[0] ?? site;

export const reviewable = (award: Award) =>
  !!award.saved || award.editions.some((e) => e.complete || e.attempt?.state === 'partial');

/** How the latest tries of an award with nothing saved went, if one went wrong. */
export function lastTry(award: Award): 'failed' | 'stopped' | null {
  const states = award.editions.flatMap((e) => (e.attempt ? [e.attempt.state] : []));
  if (states.length && states.every((state) => state === 'failed')) return 'failed';
  return states.includes('stopped') ? 'stopped' : states.includes('failed') ? 'failed' : null;
}

export const withoutComplete = (award: Award) => award.editions.filter((e) => !e.complete).map((e) => e.key);

/** The ticked editions that still exist, in the award's order. */
export const tickedKeys = (award: Award, ticks: Set<string> | undefined) =>
  award.editions.filter((e) => ticks?.has(e.key)).map((e) => e.key);

export function collectBody(awards: Award[], ticks: Map<string, Set<string>>, sample: boolean): CollectBody {
  const chosen: CollectChoice[] = awards
    .map((award) => ({ id: award.id, version: award.version, mode: 'custom' as const,
                       editions: tickedKeys(award, ticks.get(award.id)) }))
    .filter((choice) => choice.editions.length > 0);
  return { awards: chosen, sample };
}

/** A sample's choices, to send again. An award the person has since been told
 * was changed goes as it is now, without the editions that have gone. */
export const againChoices = (chosen: CollectChoice[], seen: Map<string, Award>,
                             gone: Set<string> = new Set()): CollectChoice[] => chosen
  .filter((choice) => !gone.has(choice.id))
  .map((choice) => {
    const now = seen.get(choice.id);
    if (!now) return choice;
    const kept = new Set(now.editions.map((e) => e.key));
    return { ...choice, version: now.version, editions: choice.editions.filter((key) => kept.has(key)) };
  })
  .filter((choice) => choice.editions.length > 0);

export function titleOf(names: string[]): string {
  const [first = 'Collection', ...more] = names;
  return more.length ? `${first} and ${more.length} more` : first;
}

/** The list with this award as it is now, also one that has come back. */
export const withAward = (listing: Awards, award: Award): Awards => ({
  ...listing,
  awards: listing.awards.some((a) => a.id === award.id)
    ? listing.awards.map((a) => (a.id === award.id ? award : a)) : [...listing.awards, award],
  removed: listing.removed?.filter((entry) => entry.id !== award.id),
});

export const withoutAward = (listing: Awards, removed: RemovedAward): Awards => ({
  ...listing,
  awards: listing.awards.filter((a) => a.id !== removed.id),
  removed: [removed, ...(listing.removed ?? []).filter((entry) => entry.id !== removed.id)],
});
