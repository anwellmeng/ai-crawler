import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { Award, AwardEdition } from '../api';
import { collectBody, tickedKeys, titleOf, withoutComplete } from '../awards';
import { useJobs, useMemoryChanges, useRestoreScroll, useSession } from '../context';
import { COLLECTING, startCollection } from '../start';
import { BackToLibrary, Dropped, Group, Heading, Problem } from '../ui';
import { useAwards } from './Awards';
import { day, EDITION_WORDS, plural } from '../words';

function known(edition: AwardEdition): string {
  const { complete, attempt } = edition;
  if (complete) return `${plural(complete.sites, 'website')}${complete.date ? `, ${day(complete.date)}` : ''}`;
  return attempt ? `Last try: ${EDITION_WORDS[attempt.state].toLowerCase()}` : '';
}

function Choices({ award, ticked }: { award: Award; ticked: () => void }) {
  const session = useSession();
  const memory = session.awards;
  const ticks = memory.ticks.get(award.id) ?? new Set<string>();
  const chosen = tickedKeys(award, ticks);
  const set = (keys: string[]) => {
    memory.ticks.set(award.id, new Set(keys));
    memory.note = undefined;
    memory.dropped = [];
    ticked();
    session.changed();
  };
  const allCollected = award.editions.length > 0 && !withoutComplete(award).length;
  return (
    <Group id={`choose:${award.id}`} initial summary={<><b className="grow">{award.name}</b><span className="muted">{chosen.length} selected</span></>}>
      <div className="row">
        <button type="button" aria-label={`All: every edition of ${award.name}`} onClick={() => set(award.editions.map((e) => e.key))}>All</button>
        <button type="button" aria-label={`Without a complete collection: ${award.name}`} onClick={() => set(withoutComplete(award))}>
          Without a complete collection
        </button>
        <button type="button" aria-label={`None: ${award.name}`} onClick={() => set([])}>None</button>
      </div>
      {allCollected && !chosen.length && <p>Every edition has been collected. Tick one to collect it again.</p>}
      <ul className="choices">
        {award.editions.map((edition) => (
          <li key={edition.key}>
            <label className="option">
              <input type="checkbox" checked={ticks.has(edition.key)}
                     onChange={(e) => set(e.target.checked ? [...chosen, edition.key] : chosen.filter((k) => k !== edition.key))} />
              <span>{edition.label}<small>{known(edition)}</small></span>
            </label>
          </li>
        ))}
      </ul>
    </Group>
  );
}

export function Choose() {
  const session = useSession();
  const memory = session.awards;
  useMemoryChanges();
  const { pending } = useJobs();
  const loaded = useAwards();
  const page = useRef<HTMLDivElement>(null);
  const [focusFirst, setFocusFirst] = useState(0);
  const awards = (loaded.data?.awards ?? []).filter((a) => memory.plan.includes(a.id) && !a.needs_start_pages);
  // Ticked once, when first shown. Nothing is ticked by itself after that.
  for (const award of awards) {
    if (!memory.ticks.has(award.id)) memory.ticks.set(award.id, new Set(withoutComplete(award)));
  }
  // Somebody else's change since the editions were last on screen is said, once.
  // Before the paint, so the new list and the words about it appear together.
  const [changed, setChanged] = useState<string[]>([]);
  const versions = awards.map((a) => `${a.id}:${a.version}`).join();
  useLayoutEffect(() => {
    const names = awards.filter((a) => (memory.shown.get(a.id) ?? a.version) !== a.version).map((a) => a.name);
    for (const award of awards) memory.shown.set(award.id, award.version);
    if (names.length) setChanged((old) => [...new Set([...old, ...names])]);
  }, [versions]);
  const empty = !memory.plan.length || (!!loaded.data && !awards.length);
  useEffect(() => {
    if (!empty) return;
    // What went is said there already.
    memory.notice = memory.dropped.length ? '' : 'No awards are chosen. Tick the ones you want, then choose editions.';
    location.replace('#/awards');
  }, [empty, memory]);
  useRestoreScroll(!!loaded.data);
  useEffect(() => {
    if (focusFirst) page.current?.querySelector<HTMLInputElement>('input[type=checkbox]')?.focus();
  }, [focusFirst]);

  const body = collectBody(awards, memory.ticks, false);
  const editions = body.awards.reduce((n, a) => n + a.editions.length, 0);
  const only = awards.length === 1 ? awards[0] : undefined;
  const first = only?.editions.find((e) => memory.ticks.get(only.id)?.has(e.key));
  const busy = pending.some((p) => p.key === COLLECTING);
  const note = memory.note?.at === location.hash ? memory.note : undefined;

  function press(sample: boolean) {
    if (session.starting.has(COLLECTING)) return;
    setChanged([]);
    const request = collectBody(awards, memory.ticks, sample);
    if (!request.awards.length) {
      memory.note = { at: location.hash, text: 'Tick at least one edition.' };
      awards.forEach((a) => memory.groups.set(`choose:${a.id}`, true));
      session.changed();
      setFocusFirst((n) => n + 1);
      return;
    }
    const names = request.awards.map((c) => awards.find((a) => a.id === c.id)?.name ?? c.id);
    void startCollection(session, request, titleOf(names));
  }

  return (
    <>
      <Heading>Choose editions</Heading>
      <BackToLibrary />
      <Problem error={loaded.error} retry={loaded.reload} />
      {!loaded.data && !loaded.error && <p>Loading…</p>}
      {awards.length > 0 && (
        <div ref={page} className="choosing">
          {awards.map((award) => <Choices key={award.id} award={award} ticked={() => setChanged([])} />)}
          <div className="box footer">
            <Dropped />
            {changed.map((name) => (
              <div className="note caution" role="alert" key={name}>{name} was changed by somebody since you looked. Check the editions.</div>
            ))}
            {note && <div className={`note ${note.caution ? 'caution' : 'bad'}`} role="alert">{note.text}</div>}
            <div className="row">
              <div className="grow">
                <strong role="status">{plural(editions, 'edition')} selected</strong>
                <p className="small">
                  No Claude charge. Each edition is visited in turn.
                  {first && ` A sample checks only ${first.label} and saves nothing.`}
                </p>
              </div>
              {only && <button type="button" disabled={busy} onClick={() => press(true)}>Try a sample</button>}
              <button type="button" className="primary" aria-busy={busy} onClick={() => press(false)}>
                {busy ? 'Starting…' : editions ? `Collect ${plural(editions, 'edition')}` : 'Collect editions'}
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  );
}
