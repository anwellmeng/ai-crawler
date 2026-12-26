import { useEffect } from 'react';
import { api, type CollectedEdition, type CollectJob, type Collection as Found } from '../api';
import { againChoices, titleOf } from '../awards';
import { useJobs, useLoad, useMemoryChanges, useRestoreScroll, useSession } from '../context';
import { go } from '../router';
import { COLLECTING, openReview, REVIEWING, startCollection } from '../start';
import { BackToLibrary, Bar, Dropped, Group, Heading, Problem, Tag } from '../ui';
import { describeJob, EDITION_TONE, EDITION_WORDS, ended, foundWords, editionCounts, plural, REFUSED, unread } from '../words';

function EditionLine({ edition }: { edition: CollectedEdition }) {
  const notStarted = edition.state === 'stopped' && !edition.started;
  const finished = edition.state === 'complete' || edition.state === 'partial' || edition.state === 'failed';
  return (
    <li>
      <b>{edition.label}</b>{' '}
      <Tag kind={EDITION_TONE[edition.state]}>{notStarted ? 'Not started' : EDITION_WORDS[edition.state]}</Tag>
      {finished && edition.sites !== null && <span> · {plural(edition.sites, 'website')}</span>}
      {!!edition.failed_pages && <span> · {unread(edition.failed_pages)}</span>}
      {edition.error && <small>{edition.error}</small>}
      {!!edition.refused_pages && <small className="refused">{REFUSED}</small>}
    </li>
  );
}

function Groups({ found, going }: { found: Found; going: boolean }) {
  const editions = found.awards.reduce((n, a) => n + a.editions.length, 0);
  return (
    <>
      {editions > 1 && <p className="small">A website can be in several editions, so these numbers don’t add up to the total.</p>}
      {found.awards.map((award) => {
        const troubled = award.editions.some((e) => e.state === 'partial' || e.state === 'failed');
        return (
          <Group key={award.id} id={`${found.job.id}:${going ? 'going' : 'ended'}:${award.id}`}
                 initial={going || troubled}
                 summary={<><b className="grow">{award.name}</b><span className="muted">{plural(award.websites, 'website')}</span></>}>
            <ul className="editions">{award.editions.map((e) => <EditionLine key={e.key} edition={e} />)}</ul>
          </Group>
        );
      })}
    </>
  );
}

function Note() {
  const note = useSession().awards.note;
  return note?.at === location.hash
    ? <div className={`note ${note.caution ? 'caution' : 'bad'}`} role="alert">{note.text}</div> : null;
}

function Going({ found, job, heading }: { found: Found; job: CollectJob; heading: string }) {
  const { jobs } = useSession();
  const state = useJobs();
  const words = describeJob(job, state.stopping.includes(job.id));
  return (
    <>
      <div className="box">
        {words.headline !== heading && <h2>{words.headline}</h2>}
        {words.detail && <p>{words.detail}</p>}
        {words.bar && <Bar value={words.bar} label={words.headline} />}
        <p>You can close this page or your computer. The collection carries on.</p>
        <p>No Claude charge.</p>
        <Problem error={state.errors[job.id]} />
        <div className="row actions">
          <button type="button" disabled={words.stopping || !words.canStop} onClick={() => void jobs.stop(job)}>Stop</button>
        </div>
      </div>
      <Groups found={found} going />
    </>
  );
}

/** The sample's choices, back as they were made. */
function editEditions(session: ReturnType<typeof useSession>, found: Found) {
  session.awards.plan = found.chosen.map((c) => c.id);
  for (const award of found.awards) session.awards.names.set(award.id, award.name);
  for (const choice of found.chosen) {
    session.awards.ticks.set(choice.id, new Set(choice.editions));
    // A change since the sample is news, unless it has been told already.
    session.awards.shown.set(choice.id, session.awards.seen.get(choice.id)?.version ?? choice.version);
  }
  session.awards.note = undefined;
  session.scroll.delete('#/choose');
  go('#/choose');
}

function Sample({ found }: { found: Found }) {
  const session = useSession();
  const { pending } = useJobs();
  const busy = pending.some((p) => p.key === COLLECTING);
  const award = found.awards[0];
  const edition = award?.editions[0];
  const worked = found.job.state === 'done' && found.pairs.length > 0;
  const awards = againChoices(found.chosen, session.awards.seen, session.awards.gone);
  const count = awards.reduce((n, c) => n + c.editions.length, 0);
  const collect = () => {
    const names = awards.map((c) => found.awards.find((a) => a.id === c.id)?.name ?? c.id);
    void startCollection(session, { awards, sample: false }, titleOf(names));
  };
  return (
    <>
      {award && edition && <p><b>{award.name} · {edition.label}</b></p>}
      {!worked && (
        <div className={`note ${found.job.state === 'failed' || edition?.state === 'failed' ? 'bad' : 'caution'}`}>
          <span>
            {found.pairs.length ? '' : 'The sample found no websites. '}
            {edition?.error ?? found.job.error ?? (found.job.state === 'stopped' ? 'The sample was stopped.' : '')}
          </span>
        </div>
      )}
      {worked && edition?.error && <div className="note caution">{edition.error}</div>}
      {!!edition?.refused_pages && <div className="note caution">{REFUSED}</div>}
      {found.pairs.length > 0 && (
        <ul className="box list">
          {found.pairs.map((pair, i) => (
            <li key={i}><b>{pair.url}</b><p className="small">Found on {pair.source}</p></li>
          ))}
        </ul>
      )}
      <p>Nothing was saved for review.</p>
      <Note />
      <div className="row actions">
        <button type="button" className={worked ? '' : 'primary'} onClick={() => editEditions(session, found)}>Edit editions</button>
        {count > 0 && (
          <button type="button" className={worked ? 'primary' : ''} aria-busy={busy} onClick={collect}>
            {busy ? 'Starting…' : `Collect ${plural(count, 'edition')}`}
          </button>
        )}
      </div>
    </>
  );
}

function Ended({ found }: { found: Found }) {
  const session = useSession();
  const { job } = found;
  const reviewing = session.starting.has(REVIEWING);
  const failed = job.editions.failed;
  const left = found.awards.map((a) => ({ id: a.id, keys: a.editions.filter((e) => e.state !== 'complete').map((e) => e.key) }));
  const leftCount = left.reduce((n, a) => n + a.keys.length, 0);
  const again = () => {
    const memory = session.awards;
    memory.plan = found.awards.map((a) => a.id);
    for (const award of found.awards) memory.names.set(award.id, award.name);
    for (const award of left) {
      // With nothing left, the usual ticks apply.
      if (leftCount) memory.ticks.set(award.id, new Set(award.keys));
      else memory.ticks.delete(award.id);
      memory.shown.delete(award.id);
    }
    memory.note = undefined;
    session.scroll.delete('#/choose');
    go('#/choose');
  };
  return (
    <>
      {job.state !== 'done' && (
        <div className={`note ${job.state === 'failed' ? 'bad' : 'caution'}`}>
          <span>{describeJob(job).headline}. {describeJob(job).detail}</span>
        </div>
      )}
      <p><b>{editionCounts(job.editions)}</b></p>
      {failed > 0 && (
        <div className="note caution">
          <span>
            {plural(failed, 'edition')} returned no websites.
            {found.websites > 0 && ' You can continue with the links found.'}
          </span>
        </div>
      )}
      <Note />
      <div className="row actions">
        <button type="button" onClick={again}>
          {leftCount ? `Try ${plural(leftCount, 'incomplete edition')} again…` : 'Choose editions again'}
        </button>
        {found.websites > 0 && (
          <button type="button" className="primary" disabled={reviewing} onClick={() => void openReview(session, { job: job.id })}>
            {reviewing ? 'Preparing…' : 'Review websites'}
          </button>
        )}
      </div>
      <Groups found={found} going={false} />
    </>
  );
}

export function Collection({ id }: { id: string }) {
  const session = useSession();
  useMemoryChanges();
  const state = useJobs();
  const live = state.jobs.find((j): j is CollectJob => j.kind === 'collect' && j.id === id);
  // While it is going, ask again whenever the job list says something new about it.
  const loaded = useLoad(`collection:${id}`, () => api.collection(id),
                         live && !ended(live) ? JSON.stringify(live) : state.version);
  const gone = loaded.error?.status === 404;
  const found = gone ? undefined : loaded.data;
  const going = !!found && !ended(found.job);
  const job = found && going && live ? live : found?.job;
  useRestoreScroll(!!found);

  // Started elsewhere since the list was last asked for: ask, so that it is followed.
  const unfollowed = going && !live;
  useEffect(() => { if (unfollowed) session.jobs.poke(); }, [unfollowed, session]);
  useEffect(() => {
    if (gone && session.tabs.awards === `#/collection/${id}`) delete session.tabs.awards;
  }, [gone, id, session]);

  let heading = 'Collection';
  if (found) {
    if (going) heading = found.sample ? 'Trying a sample' : 'Collecting websites';
    else if (!found.sample) heading = foundWords(found.websites);
    else if (found.job.state !== 'done') heading = describeJob(found.job).headline;
    else heading = found.pairs.length ? 'Sample ready' : 'No websites found';
  }
  return (
    <>
      <Heading>{heading}</Heading>
      <BackToLibrary />
      <Dropped />
      {gone && <div className="box"><p>This collection isn’t here any more.</p></div>}
      {!gone && <Problem error={loaded.error} retry={loaded.reload} />}
      {!found && !loaded.error && <p>Loading…</p>}
      {found && job && going && <Going found={found} job={job} heading={heading} />}
      {found && !going && (found.sample ? <Sample found={found} /> : <Ended found={found} />)}
    </>
  );
}
