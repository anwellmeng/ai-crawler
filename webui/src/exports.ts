// The mailing list's two steps: preview the numbers, then save the file. No React here.
import { api, ApiError, type ExportFile, type ExportPreview } from './api';
import type { Session } from './context';
import { addressCount, addressKey, forgetTicks, refetch, saveFile, type ResultsMemory } from './results';
import { number, plural } from './words';

/** Longest wait between two asks while mail domains are checked. */
const MAX_WAIT_MS = 10_000;

export const STILL_GOING = 'Exporting is possible when the search ends.';

/** The ticks changed or Cancel was pressed: what was previewed no longer holds. */
export function closeExport(memory: ResultsMemory): void {
  // A confirm already sent may still make the file, so its answer is waited for.
  if (memory.export?.sent) memory.export.stale = true;
  else memory.export = undefined;
}

export async function previewExport(session: Session, run: string, memory: ResultsMemory,
                                    selection: string[]): Promise<void> {
  if (memory.export?.busy) return;
  const mine: NonNullable<ResultsMemory['export']> = { selection, busy: true, sent: false };
  memory.export = mine;
  memory.said = undefined;
  session.changed();
  try {
    mine.preview = await api.previewExport(run, selection);
  } catch (failure) {
    if (!(failure instanceof ApiError)) throw failure;
    mine.error = failure.message;
  }
  mine.busy = false;
  session.changed();
}

/** Confirm the previewed list, waiting while its domains are checked. The same
 * preview is sent each time, so a lost reply can't make a second file. */
export async function saveExport(session: Session, run: string, memory: ResultsMemory): Promise<void> {
  const mine = memory.export;
  if (!mine?.preview || mine.busy) return;
  const preview = mine.preview.id;
  mine.busy = true;
  mine.changed = false;
  mine.error = undefined;
  memory.said = undefined;
  session.changed();
  for (let wait = 1_000; ; wait = Math.min(MAX_WAIT_MS, wait * 2)) {
    mine.sent = true;
    let reply: ExportFile | { checking: number };
    try {
      reply = await api.confirmExport(preview);
    } catch (failure) {
      if (!(failure instanceof ApiError)) throw failure;
      mine.sent = false;
      mine.busy = false;
      mine.checking = undefined;
      const newer = (failure.data as { preview?: ExportPreview } | null)?.preview;
      if (mine.stale || failure.status === 404) {
        memory.export = undefined;
        if (!mine.stale) memory.said = { bad: true, text: 'That preview is gone. Press Export mailing list again.' };
      } else if (failure.status === 409 && newer) {
        mine.preview = newer;
        mine.changed = true;
        refetch(memory);
      } else {
        mine.error = failure.lost ? `It isn’t known whether that was saved. Press Save CSV to ask again. ${failure.message}` : failure.message;
      }
      session.changed();
      return;
    }
    mine.sent = false;
    if (!('checking' in reply)) return saved(session, run, memory, mine.selection, reply);
    if (mine.stale) memory.export = undefined;
    mine.checking = reply.checking;
    session.changed();
    if (memory.export !== mine) return;
    await new Promise((done) => setTimeout(done, wait));
    if (memory.export !== mine) return;
  }
}

async function saved(session: Session, run: string, memory: ResultsMemory, selection: string[],
                     file: ExportFile): Promise<void> {
  memory.export = undefined;
  // Exported now: in every search they take the default again, which is unticked.
  const exported = selection.map(addressKey);
  forgetTicks(session, exported);
  for (const key of [...session.data.keys()]) {
    if (key.startsWith('results:') && key !== `results:${run}`) session.data.delete(key);
  }
  let words: { bad: boolean; text: string };
  try {
    saveFile({ ...(await api.exportFile(file.id)), name: file.file_name });
    words = { bad: false, text: `Saved ${file.file_name}: ${addressCount(file.written)}.` };
  } catch (failure) {
    if (!(failure instanceof ApiError)) throw failure;
    words = {
      bad: true,
      text: failure.status === 410 ? failure.message
        : `The list was made, but the file didn’t download. Use Download again. ${failure.message}`,
    };
  }
  memory.said = words;
  refetch(memory);
  session.changed();
}

export function previewWords(p: ExportPreview): string[] {
  const left = p.not_included;
  const parts = (found: [number | undefined, string][]) =>
    found.filter(([n]) => n).map(([n, words]) => `${number(n!)} ${words}`).join(', ');
  const out = parts([[left.excluded, 'excluded'], [left.exported_before, 'exported before'], [left.unticked, 'unticked']]);
  const stopped = parts([[p.blocked.listed, 'on the do-not-email list'], [p.blocked.dead, "with a mail domain that can't take mail"],
                         [p.blocked.unverified, 'to check by hand'], [p.blocked.repeat, 'listed on another site']]);
  return [
    `Export ${addressCount(p.total)}: ${plural(p.authors, 'author')}, ${plural(p.reps, 'agent or publicist', 'agents or publicists')}.`,
    p.publisher_possible ? `${number(p.publisher_possible)} may be the publisher's.` : '',
    p.again ? `${number(p.again)} of them ${p.again === 1 ? 'was' : 'were'} exported before.` : '',
    out && `Not included: ${out}.`,
    stopped && `Can't be emailed: ${stopped}.`,
  ].filter(Boolean);
}
