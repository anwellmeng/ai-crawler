// What the Award library asks the service to do: a collection, a review of what
// was collected, and changes to the library. One place, so none is asked twice.
import { api, ApiError, newKey, type Award, type Awards, type CollectBody, type ReviewBody } from './api';
import { drop, forget, withAward, withoutAward } from './awards';
import type { Session } from './context';
import { go } from './router';
import { ended } from './words';

export const COLLECTING = 'collect';
export const REVIEWING = 'review-awards';

function relist(session: Session, change: (listing: Awards) => Awards): void {
  const listing = session.data.get('awards') as Awards | undefined;
  if (listing) session.data.set('awards', change(listing));
  session.awards.round += 1;
}

/** Ask for the library as it is now; undefined if that didn't work either. */
async function fetchAwards(session: Session): Promise<Awards | undefined> {
  try {
    const listing = await api.awards();
    session.data.set('awards', listing);
    session.awards.round += 1;
    return listing;
  } catch (failure) {
    if (!(failure instanceof ApiError)) throw failure;
    session.awards.round += 1;
    return undefined;
  }
}

/** A 409 about awards: show what is there now. `award` is null when one of them
 * has gone from the library. null for any other failure. */
export async function showChanged(session: Session, failure: ApiError, ids: string[]): Promise<{ award: Award | null } | null> {
  const data = failure.data as { award?: Award | null } | null;
  if (failure.status !== 409 || !data || data.award === undefined) return null;
  const memory = session.awards;
  const award = data.award;
  if (award) {
    relist(session, (listing) => withAward(listing, award));
    memory.seen.set(award.id, award);
    memory.shown.set(award.id, award.version);
    return { award };
  }
  const listing = await fetchAwards(session);
  const gone = listing ? ids.filter((id) => !listing.awards.some((a) => a.id === id)) : ids.length === 1 ? ids : [];
  drop(memory, gone, listing);
  if (!gone.length) memory.dropped.push('An award was removed from the library by somebody.');
  return { award: null };
}

/** Ask for one collection. The same request after a lost reply carries the same
 * key, so it can't start a second one. */
export async function startCollection(session: Session, body: CollectBody, title: string): Promise<void> {
  const memory = session.awards;
  if (session.starting.has(COLLECTING)) return;
  session.starting.add(COLLECTING);
  const from = location.hash;
  const sent = JSON.stringify(body);
  let kept = memory.key?.body === sent ? memory.key : { body: sent, key: newKey() };
  memory.key = kept;
  memory.note = undefined;
  memory.dropped = [];
  session.jobs.addPending(COLLECTING, title);
  session.changed();
  try {
    const known = new Set(session.jobs.getSnapshot().jobs.map((job) => job.id));
    let job = await api.collect(body, kept.key);
    // The key's first use did arrive, and that job is already over: ask anew.
    if (ended(job) && known.has(job.id)) {
      kept = { body: sent, key: newKey() };
      memory.key = kept;
      job = await api.collect(body, kept.key);
    }
    memory.key = undefined;
    session.jobs.removePending(COLLECTING);
    session.jobs.adopt(job);
    // A sample keeps the choices; a collection has used them.
    if (!body.sample) body.awards.forEach((award) => { memory.ticks.delete(award.id); memory.shown.delete(award.id); });
    if (session.tabs.awards === from) session.tabs.awards = `#/collection/${job.id}`;
    if (location.hash === from) go(`#/collection/${job.id}`);
  } catch (failure) {
    session.jobs.removePending(COLLECTING);
    if (!(failure instanceof ApiError)) throw failure;
    if (!failure.lost) memory.key = undefined;
    const changed = await showChanged(session, failure, body.awards.map((a) => a.id));
    if (changed?.award) {
      memory.note = { at: from, caution: true,
        text: `${changed.award.name} was changed by somebody since you looked, so nothing was started. Check the editions, then press Collect again.` };
    } else if (changed) {
      const left = body.awards.some((a) => !memory.gone.has(a.id));
      memory.note = { at: from, caution: true, text: `Nothing was started.${left ? ' Press Collect again for the others.' : ''}` };
    } else {
      memory.note = { at: from, text: failure.message };
      if (failure.lost) session.jobs.poke();
    }
  } finally {
    session.starting.delete(COLLECTING);
    session.changed();
  }
}

/** Make a list to review from collected links. Free, and nothing is visited. */
export async function openReview(session: Session, body: ReviewBody): Promise<void> {
  if (session.starting.has(REVIEWING)) return;
  session.starting.add(REVIEWING);
  const from = location.hash;
  session.awards.note = undefined;
  session.awards.dropped = [];
  session.changed();
  try {
    const review = await api.reviewAwards(body);
    session.data.set(`review:${review.id}`, review);
    session.data.delete('reviews');
    // Someone who moved on finds it under "Lists you haven't started".
    if (location.hash === from) go(`#/review/${review.id}`);
  } catch (failure) {
    if (!(failure instanceof ApiError)) throw failure;
    const ids = 'job' in body ? (body.award ? [body.award] : []) : body.awards.map((a) => a.id);
    const changed = await showChanged(session, failure, ids);
    session.awards.note = { at: from, caution: !!changed,
      text: !changed ? failure.message
        : changed.award ? `${changed.award.name} was changed by somebody since you looked. Nothing was prepared. Press the button again.`
          : 'Nothing was prepared.' };
  } finally {
    session.starting.delete(REVIEWING);
    session.changed();
  }
}

const UNKNOWN = 'It isn’t known whether that was saved. This shows the library as it is now.';
const SINCE = 'Somebody changed this award since you looked. Nothing was changed.';

/** One change to one award at a time, whatever it is. */
async function change(session: Session, id: string, work: (from: string) => Promise<void>): Promise<void> {
  const slot = `change:${id}`;
  if (session.starting.has(slot)) return;
  session.starting.add(slot);
  const memory = session.awards;
  memory.asking = '';
  memory.said = undefined;
  memory.notice = '';
  memory.dropped = [];
  session.changed();
  try {
    await work(location.hash);
  } finally {
    session.starting.delete(slot);
    session.changed();
  }
}

/** Say it where it happened, and take the focus there if the person still is. */
function tell(session: Session, from: string, where: 'notice' | { id: string; bad: boolean }, text: string): void {
  const memory = session.awards;
  if (where === 'notice') memory.notice = text;
  else memory.said = { ...where, text };
  if (location.hash === from) memory.focus = where === 'notice' ? 'notice' : `said:${where.id}`;
}

/** Make an earlier version the one everyone uses; `removed` brings an award back. */
export function restoreAward(session: Session, id: string, name: string, version: number, to: number,
                             removed = false): Promise<void> {
  return change(session, id, async (from) => {
    const memory = session.awards;
    try {
      const award = await api.restoreAward(id, version, to);
      relist(session, (listing) => withAward(listing, award));
      memory.gone.delete(id);
      memory.shown.delete(id);
      if (removed) {
        memory.open.add(id);
        memory.removedPast.delete(id);
        tell(session, from, 'notice', `${award.name} was restored. Everyone can collect it now.`);
      } else {
        tell(session, from, { id, bad: false }, 'Restored. Everyone uses this version now.');
      }
    } catch (failure) {
      if (!(failure instanceof ApiError)) throw failure;
      if (removed) {
        const now = (failure.data as { award?: Award | null } | null)?.award;
        if (failure.status === 409 && now) {
          relist(session, (listing) => withAward(listing, now));
          tell(session, from, 'notice', `${now.name} was changed by somebody since you looked. Nothing was changed.`);
        } else {
          if (failure.lost || failure.status === 409) await fetchAwards(session);
          tell(session, from, { id, bad: true },
               failure.lost ? UNKNOWN : failure.status === 409 ? `${SINCE} Try again.` : failure.message);
        }
        return;
      }
      const changed = await showChanged(session, failure, [id]);
      if (changed?.award) tell(session, from, { id, bad: true }, `${SINCE} Check the history, then try again.`);
      else if (changed) tell(session, from, 'notice', `Nothing was changed. ${name} is no longer in the library.`);
      else {
        if (failure.lost) await fetchAwards(session);
        tell(session, from, { id, bad: true }, failure.lost ? UNKNOWN : failure.message);
      }
    }
  });
}

/** Take an added award out of the library, for everyone. */
export function removeAward(session: Session, award: Award): Promise<void> {
  return change(session, award.id, async (from) => {
    const memory = session.awards;
    try {
      const { removed } = await api.removeAward(award.id, award.version);
      relist(session, (listing) => withoutAward(listing, removed));
      forget(memory, award.id);
      // A list that arrived before this reply may have said somebody else did it.
      memory.dropped = [];
      tell(session, from, 'notice', `${award.name} was removed for everyone. It can be restored under Removed awards.`);
    } catch (failure) {
      if (!(failure instanceof ApiError)) throw failure;
      const changed = await showChanged(session, failure, [award.id]);
      if (changed?.award) tell(session, from, { id: award.id, bad: true }, `${SINCE} Check it, then try again.`);
      else if (changed) tell(session, from, 'notice', 'Nothing was changed.');
      else {
        if (failure.lost) await fetchAwards(session);
        // Gone after all: the list page says so, not the award's own details.
        const listing = session.data.get('awards') as Awards | undefined;
        if (failure.lost && listing && !listing.awards.some((a) => a.id === award.id)) {
          forget(memory, award.id);
          tell(session, from, 'notice', `The reply was lost, but ${award.name} is no longer in the library.`);
        } else {
          tell(session, from, { id: award.id, bad: true }, failure.lost ? UNKNOWN : failure.message);
        }
      }
    }
  });
}
