import { api, ApiError, type Awards, type ImportChoice, type ImportPreview } from '../api';
import { withAward } from '../awards';
import { useMemoryChanges, useRestoreScroll, useSession, type Session } from '../context';
import { go } from '../router';
import { differenceLines, editionsLine, MAX_AWARD_BYTES, newImportMemory, who } from '../sharing';
import { BackToLibrary, DropBox, Heading, useFocus } from '../ui';
import { day } from '../words';

const IMPORTING = 'import';

/** Ask what saving this file would do. Nothing is written. `again` after a lost reply to a save. */
async function check(session: Session, file: File, again = false): Promise<void> {
  const memory = session.importing;
  const from = location.hash;
  Object.assign(memory, { file, preview: undefined, reading: file.name, error: '', alert: '' });
  session.changed();
  try {
    memory.preview = await api.previewImport(file);
    if (again) memory.alert = 'It isn’t known whether it was saved, so the file was checked again.';
    if (location.hash === from) session.awards.focus = 'preview';
  } catch (failure) {
    if (!(failure instanceof ApiError)) throw failure;
    memory.error = again ? `It isn’t known whether it was saved. ${failure.message}` : failure.message;
    // Kept after a lost reply, so that it can be checked again.
    if (!again && !failure.lost) memory.file = undefined;
  } finally {
    memory.reading = '';
    session.changed();
  }
}

/** One request at a time: a second file or press does nothing. */
async function alone(session: Session, work: () => Promise<void>): Promise<void> {
  if (session.starting.has(IMPORTING)) return;
  session.starting.add(IMPORTING);
  try {
    await work();
  } finally {
    session.starting.delete(IMPORTING);
    session.changed();
  }
}

function choose(session: Session, file: File | undefined): void {
  if (!file) return;
  void alone(session, async () => {
    if (file.size > MAX_AWARD_BYTES) {
      session.importing = { ...newImportMemory(), error: 'That file is too big to be an award.' };
      return;
    }
    await check(session, file);
  });
}

function save(session: Session, choice: ImportChoice): void {
  void alone(session, async () => {
    const memory = session.importing;
    const { file, preview } = memory;
    if (!file || !preview) return;
    const from = location.hash;
    Object.assign(memory, { saving: choice, error: '', alert: '' });
    session.changed();
    try {
      const { award } = await api.importAward(file, choice, preview.stamp);
      const awards = session.awards;
      const listing = session.data.get('awards') as Awards | undefined;
      if (listing) session.data.set('awards', withAward(listing, award));
      awards.round += 1;
      awards.gone.delete(award.id);
      awards.shown.delete(award.id);
      awards.open.add(award.id);
      awards.dropped = [];
      awards.said = undefined;
      const replaced = choice === 'replace' || preview.case === 'differs_builtin';
      awards.notice = replaced ? `${award.name} was replaced for everyone.`
        : `${award.name} was added. Everyone can collect it now.`;
      session.importing = newImportMemory();
      session.scroll.delete('#/awards');
      if (session.tabs.awards === from) session.tabs.awards = '#/awards';
      if (location.hash === from) {
        awards.focus = 'notice';
        go('#/awards');
      }
    } catch (failure) {
      if (!(failure instanceof ApiError)) throw failure;
      const now = (failure.data as { preview?: ImportPreview } | null)?.preview;
      memory.saving = '';
      if (failure.status === 409 && now) {
        Object.assign(memory, { preview: now, alert: failure.message });
        if (location.hash === from) session.awards.focus = 'preview';
      } else if (failure.lost) {
        session.awards.round += 1;
        await check(session, file, true);
      } else {
        memory.error = failure.message;
      }
    }
  });
}

function Preview({ preview }: { preview: ImportPreview }) {
  const session = useSession();
  const { saving, alert } = session.importing;
  const heading = useFocus<HTMLHeadingElement>('preview');
  const { award, removed, comparison, copy, last_change: last } = preview;
  const kind = preview.case;
  const listing = session.data.get('awards') as Awards | undefined;
  const mine = listing?.awards.find((a) => a.id === award.id)?.name;
  const button = (choice: ImportChoice, label: string, primary = true) => preview.choices.includes(choice) && (
    <button type="button" className={primary ? 'primary' : ''} disabled={!!saving} aria-busy={saving === choice}
            onClick={() => save(session, choice)}>
      {saving === choice ? 'Saving…' : label}
    </button>
  );
  return (
    <section className="box preview" aria-label="What the file holds">
      {alert && <div className="note caution" role="alert">{alert}</div>}
      <h2 ref={heading} tabIndex={-1}>{award.name}</h2>
      <p>{award.site}</p>
      <p>{editionsLine(award.editions, award.first_labels)}</p>
      {kind === 'new' && (
        <p><b>{removed
          ? `It was removed from the library by ${who(removed)} on ${day(removed.at)}. Adding it brings it back.`
          : 'New to the library.'}</b></p>
      )}
      {(kind === 'same_builtin' || kind === 'same_local') && (
        <p><b>Already in the library, exactly like this. Nothing to import.</b></p>
      )}
      {kind === 'differs_builtin' && <p><b>The library has a built-in award like this one, and it differs.</b></p>}
      {kind === 'differs_local' && (
        <p>
          <b>The library has this award already, and it differs.</b>
          {last && ` Last changed by ${who(last)} on ${day(last.at)}.`}
        </p>
      )}
      {comparison && (kind === 'differs_builtin' || kind === 'differs_local') && (
        <ul className="lines">
          {differenceLines(comparison, award.name, mine).map((text, i) => <li key={i}>{text}</li>)}
        </ul>
      )}
      {copy && <p>This file is already in the library as {copy.name}.</p>}
      {kind === 'differs_builtin' && (
        <p>Replacing it changes it for everyone. You can go back to the built-in one in its Details.</p>
      )}
      {kind === 'differs_local' && <p>Replacing changes it for everyone. The earlier one stays in its history.</p>}
      <div className="row actions">
        <button type="button" disabled={!!saving} onClick={() => {
          session.importing = newImportMemory();
          session.awards.focus = 'file';
          session.changed();
        }}>Cancel</button>
        {kind === 'new' && button('save', 'Add to library')}
        {kind === 'differs_builtin' && button('save', 'Replace the built-in one')}
        {button('replace', 'Replace the shared one')}
        {button('keep_both', 'Keep both', false)}
      </div>
    </section>
  );
}

export function Import() {
  const session = useSession();
  useMemoryChanges();
  const { file, preview, reading, saving, error } = session.importing;
  const chooser = useFocus<HTMLInputElement>('file');
  useRestoreScroll(true);
  return (
    <>
      <Heading note="An award file shares the setup, not websites or contacts.">Import an award</Heading>
      <BackToLibrary />
      <DropBox title="The award file" hint="Choose an award file (.json), or drop it here. You can look before anything is saved."
               accept=".json,application/json" disabled={!!reading || !!saving} inputRef={chooser}
               onFile={(chosen) => choose(session, chosen)}>
        {reading && <p role="status">Reading {reading}…</p>}
        {error && <div className="note bad" role="alert">{error}</div>}
        {error && file && !preview && !reading && (
          <div>
            <button type="button" onClick={() => void alone(session, () => check(session, file))}>Check {file.name} again</button>
          </div>
        )}
      </DropBox>
      {preview && <Preview preview={preview} />}
    </>
  );
}
