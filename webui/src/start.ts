// The two things the Award library asks the service to make: a collection, and a
// review of what was collected. One place, so neither can be asked for twice.
import { api, ApiError, newKey, type Award, type Awards, type CollectBody, type ReviewBody } from './api';
import { withAward } from './awards';
import type { Session } from './context';
import { go } from './router';
import { ended } from './words';

export const COLLECTING = 'collect';
export const REVIEWING = 'review-awards';

function replaceAward(session: Session, award: Award): void {
  const listing = session.data.get('awards') as Awards | undefined;
  if (listing) session.data.set('awards', withAward(listing, award));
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
    const award = (failure.data as { award?: Award } | null)?.award;
    if (failure.status === 409 && award) {
      replaceAward(session, award);
      memory.seen.set(award.id, award);
      memory.shown.set(award.id, award.version);
      memory.note = { at: from, caution: true,
        text: `${award.name} was changed by somebody since you looked, so nothing was started. Check the editions, then press Collect again.` };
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
  session.changed();
  try {
    const review = await api.reviewAwards(body);
    session.data.set(`review:${review.id}`, review);
    session.data.delete('reviews');
    // Someone who moved on finds it under "Lists you haven't started".
    if (location.hash === from) go(`#/review/${review.id}`);
  } catch (failure) {
    if (!(failure instanceof ApiError)) throw failure;
    session.awards.note = { at: from, text: failure.message };
  } finally {
    session.starting.delete(REVIEWING);
    session.changed();
  }
}
