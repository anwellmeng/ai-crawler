import { useState, type DragEvent } from 'react';
import { api, ApiError, type Run, type SearchJob, type Unusable } from '../api';
import { useJobs, useLoad, useRestoreScroll, useSession } from '../context';
import { go } from '../router';
import { Heading, Problem, Tag } from '../ui';
import { day, ended, money, plural, runName } from '../words';

const MAX_BYTES = 5 * 1024 * 1024;

function Upload() {
  const session = useSession();
  const [reading, setReading] = useState<string>();
  const [error, setError] = useState<{ text: string; unusable: Unusable[] }>();
  const [over, setOver] = useState(false);

  async function open(file: File | undefined) {
    if (!file || reading) return;
    setError(undefined);
    if (file.size > MAX_BYTES) {
      setError({ text: 'This file is larger than 5 MB. Split it into smaller lists.', unusable: [] });
      return;
    }
    setReading(file.name);
    const from = location.hash;
    try {
      const review = await api.upload(file);
      session.data.set(`review:${review.id}`, review);
      // Someone who moved on finds it under "Lists you haven't started".
      if (location.hash === from) go(`#/review/${review.id}`);
    } catch (failure) {
      if (!(failure instanceof ApiError)) throw failure;
      const data = failure.data as { unusable?: Unusable[] } | null;
      setError({ text: failure.message, unusable: data?.unusable ?? [] });
    } finally {
      setReading(undefined);
    }
  }

  const drag = (event: DragEvent, on: boolean) => { event.preventDefault(); setOver(on); };
  return (
    <div className={`box drop ${over ? 'over' : ''}`} onDragOver={(e) => drag(e, true)} onDragLeave={(e) => drag(e, false)}
         onDrop={(e) => { drag(e, false); void open(e.dataTransfer.files[0]); }}>
      <h2>Your list of author websites</h2>
      <p>Choose a CSV or Excel file, or drop it here. You can check the list before anything starts.</p>
      <label className="button primary file">
        Choose a file
        <input type="file" accept=".csv,.xlsx,.xlsm" disabled={!!reading}
               onChange={(e) => { void open(e.target.files?.[0]); e.target.value = ''; }} />
      </label>
      {reading && <p role="status">Reading {reading}…</p>}
      {error && (
        <div className="note bad" role="alert">
          <span>{error.text}</span>
          {error.unusable.length > 0 && (
            <ul>{error.unusable.slice(0, 10).map((u) => <li key={u.line}>Line {u.line}: {u.text}</li>)}</ul>
          )}
        </div>
      )}
    </div>
  );
}

const RUN_WORDS: Record<Run['state'], [string, '' | 'good' | 'caution' | 'bad']> = {
  new: ['Not started', ''], running: ['Going', ''], stopped: ['Stopped', 'caution'],
  finished: ['Finished', 'good'], failed: ['Failed', 'bad'],
};

function RecentRun({ run }: { run: Run }) {
  const { jobs } = useSession();
  const state = useJobs();
  const live = state.jobs.find((j): j is SearchJob => j.kind !== 'collect' && j.run_id === run.id);
  const job = live && (!run.job || live.created_at >= run.job.created_at) ? live : run.job;
  const going = job ? !ended(job) : run.state === 'running';
  const current = going ? 'running' : job ? (job.state === 'done' ? 'finished' : job.state as 'stopped' | 'failed') : run.state;
  const [words, kind] = RUN_WORDS[current];
  const name = runName(run);
  const busy = state.pending.some((p) => p.key === run.id);
  return (
    <li className="item">
      <div className="grow">
        <b>{name}</b>
        <small>{day(run.created_at)} · {plural(run.websites, 'website')} · Claude cost {money(job && going ? job.cost : run.cost)}</small>
        {state.errors[run.id] && <span className="error" role="alert">{state.errors[run.id]}</span>}
      </div>
      <Tag kind={kind}>{words}</Tag>
      <div className="row">
        {going && <a className="button" href={`#/run/${run.id}`}>View progress</a>}
        {!going && (current === 'stopped' || current === 'failed') && (
          <button type="button" disabled={busy} aria-label={`Resume ${name}`} onClick={() => void jobs.resume(run.id, name, job)}>
            {busy ? 'Starting…' : 'Resume'}
          </button>
        )}
        {!going && !!job?.charge_unknown && (
          <a className="button" href={`#/run/${run.id}`}>Unclear charges: {plural(job.charge_unknown, 'website')}</a>
        )}
        {current !== 'new' && <a className="button" href={`#/results/${run.id}`} aria-label={`View results of ${name}`}>View results</a>}
      </div>
    </li>
  );
}

export function Find() {
  const { version } = useJobs();
  const key = useLoad('key', api.key);
  const reviews = useLoad('reviews', api.reviews);
  const runs = useLoad('runs', () => api.runs(), version);
  useRestoreScroll(!!runs.data && !!reviews.data);
  const noKey = key.data && (!key.data.configured || key.data.state === 'rejected');
  return (
    <>
      <Heading note="Start from book awards or your own list. The app visits the websites and uses Claude, with your own key, to find contact addresses.">
        Find contacts
      </Heading>
      {noKey && (
        <div className="note caution">
          <span>
            {key.data?.configured ? 'Anthropic refused your saved Claude key.' : 'You haven’t saved a Claude key yet.'}
            {' '}You can look at a list, but a search can’t start without one.
          </span>
          <a className="button" href="#/settings">{key.data?.configured ? 'Replace it in Settings' : 'Add it in Settings'}</a>
        </div>
      )}
      <h2>Where are your author websites coming from?</h2>
      <div className="sources">
        <div className="box">
          <h2>Collect from book awards</h2>
          <p>Choose award editions and gather website links, with no Claude charge.</p>
          <button type="button" className="primary" onClick={() => go('#/awards')}>Open award library</button>
        </div>
        <Upload />
      </div>
      <Problem error={reviews.error} retry={reviews.reload} />
      {!!reviews.data?.reviews.length && (
        <>
          <h2>Lists you haven’t started</h2>
          <ul className="box list">
            {reviews.data.reviews.map((review) => (
              <li className="item" key={review.id}>
                <div className="grow">
                  <b>{review.file_name}</b>
                  <small>{day(review.created_at)} · {plural(review.total, 'website')}</small>
                </div>
                <a className="button" href={`#/review/${review.id}`} aria-label={`Open ${review.file_name}`}>Open</a>
              </li>
            ))}
          </ul>
        </>
      )}
      <h2>Recent searches</h2>
      <Problem error={runs.error} retry={runs.reload} />
      {!runs.data && !runs.error && <p>Loading…</p>}
      {runs.data && !runs.data.runs.length && <p>No searches yet.</p>}
      {!!runs.data?.runs.length && (
        <ul className="box list">{runs.data.runs.map((run) => <RecentRun run={run} key={run.id} />)}</ul>
      )}
    </>
  );
}
