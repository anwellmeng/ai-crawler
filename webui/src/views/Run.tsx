import { useState } from 'react';
import { api, type SearchJob } from '../api';
import { useJobs, useLoad, useRestoreScroll, useSession } from '../context';
import { Bar, Confirm, Heading, Problem, Tag, useReturnFocus } from '../ui';
import { costSoFar, describeJob, ended, money, plural, runName, stepOf, STEPS } from '../words';

export function Run({ id }: { id: string }) {
  const { jobs } = useSession();
  const state = useJobs();
  const loaded = useLoad(`run:${id}`, () => api.run(id), state.version);
  const [asking, setAsking] = useState(false);
  const [askButton, backToAsk] = useReturnFocus<HTMLButtonElement>(asking);
  const run = loaded.data;
  const live = state.jobs.find((j): j is SearchJob => j.kind === 'search' && j.run_id === id);
  const job = live && (!run?.job || live.created_at >= run.job.created_at) ? live : run?.job ?? live;
  useRestoreScroll(!!run);

  const name = run ? runName(run) : job ? runName(job) : '';
  const busy = state.pending.some((p) => p.key === id);
  const words = job && describeJob(job, state.stopping.includes(job.id));
  const over = job ? ended(job) : run?.state !== 'running';
  const current = job && !over ? stepOf(job) : null;
  const resumable = over && (job ? job.state !== 'done' : run?.state === 'stopped' || run?.state === 'failed');
  const unknown = job?.charge_unknown ?? 0;
  const error = job?.error ?? run?.error;

  return (
    <>
      <Heading note={name}>Search progress</Heading>
      <Problem error={loaded.error?.status === 404 ? "This search isn't here any more." : loaded.error}
               retry={loaded.error?.status === 404 ? undefined : loaded.reload} />
      {!run && !loaded.error && <p>Loading…</p>}
      {run && loaded.error?.status !== 404 && (
        <>
          <div className="box">
            {busy ? (
              <>
                <h2>Starting…</h2>
                <p>This usually takes one to two minutes.</p>
                <Bar value="busy" label="Starting" />
              </>
            ) : words ? (
              <>
                <h2>{words.headline}</h2>
                {words.detail && !(over && error) && <p>{words.detail}</p>}
                {words.bar && <Bar value={words.bar} label={words.headline} />}
              </>
            ) : <h2>Not started</h2>}
            {!over && <p>You can close this page or your computer. The search carries on.</p>}
            {error && <div className="note bad" role="alert">{error}</div>}
            <p>
              {plural(run.websites, 'website')} in this search
              {job && job.sites.total > 0 && `, ${job.sites.done} finished`}. {job ? costSoFar(job) : `Claude cost ${money(run.cost)}`}.
            </p>
            <Problem error={state.errors[id]} />
            <div className="row actions">
              {job && !over && (
                <button type="button" disabled={words?.stopping} onClick={() => void jobs.stop(job)}>Stop</button>
              )}
              <a className="button" href={`#/results/${id}`}>{over ? 'View results' : 'View results so far'}</a>
              {resumable && (
                <button type="button" className="primary" disabled={busy} onClick={() => void jobs.resume(id, name, job)}>Resume</button>
              )}
            </div>
          </div>

          <ol className="box list steps">
            {STEPS.map((step, i) => {
              const n = i + 1;
              const done = job?.state === 'done' || (current !== null && n < current);
              return (
                <li key={step} className="item" aria-current={n === current ? 'step' : undefined}>
                  <span className="grow">{n}. {step}</span>
                  {done && <Tag kind="good">Done</Tag>}
                  {n === current && <Tag>Now</Tag>}
                </li>
              );
            })}
          </ol>

          {unknown > 0 && (
            <div className="box">
              <h2>Claude may already have charged you for {plural(unknown, 'website')}</h2>
              <p>A request was sent and its answer was lost, so nothing asks again by itself. What it cost isn’t known and isn’t in the total.</p>
              {!over && <p>You can decide when this search has ended.</p>}
              {over && !asking && (
                <button ref={askButton} type="button" disabled={busy} onClick={() => setAsking(true)}>Ask Claude again (may cost again)</button>
              )}
              {over && asking && (
                <Confirm
                  question={`Send ${plural(unknown, 'website')} to Claude again? You may be charged twice.`}
                  yes="Yes, ask again" onNo={() => { backToAsk(); setAsking(false); }}
                  onYes={() => { setAsking(false); void jobs.retryCharged(id, name, job); }} />
              )}
            </div>
          )}
        </>
      )}
    </>
  );
}
