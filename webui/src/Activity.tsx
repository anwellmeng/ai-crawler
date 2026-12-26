// One line under the tabs for each search or collection that is going, or has just ended.
import { useJobs, useSession } from './context';
import { subject } from './jobs';
import { Bar } from './ui';
import { costSoFar, describeJob, ended, jobName } from './words';

export function Activity() {
  const { jobs } = useSession();
  const state = useJobs();
  const pending = new Set(state.pending.map((p) => p.key));
  // What is still going comes first, so that its Stop isn't scrolled away.
  const shown = state.jobs.filter((job) => !pending.has(subject(job)) && !(ended(job) && state.dismissed.includes(job.id)))
    .sort((a, b) => Number(ended(a)) - Number(ended(b)));
  const orphanErrors = Object.entries(state.errors).filter(([run]) => !shown.some((job) => subject(job) === run));
  if (!shown.length && !state.pending.length && !state.lost && !orphanErrors.length) return null;
  return (
    <section className="activity" aria-label="Your searches and collections">
      <div className="wrap">
        {state.lost && (
          <div className="line">
            <strong>Lost contact, trying again</strong>
            <span className="grow">What you see may be out of date.</span>
            <button type="button" onClick={jobs.poke}>Try now</button>
          </div>
        )}
        {state.pending.map((item) => (
          <div className="line" key={item.key}>
            <div className="grow">
              <span className="name">{item.name}</span> <strong>Starting…</strong>
              <span className="muted"> This usually takes one to two minutes.</span>
              <Bar value="busy" label={`${item.name}: starting`} />
            </div>
          </div>
        ))}
        {orphanErrors.map(([run, text]) => <div className="line problem" key={run} role="alert">{text}</div>)}
        {shown.map((job) => {
          const words = describeJob(job, state.stopping.includes(job.id));
          const name = jobName(job);
          const search = job.kind === 'collect' ? null : job;
          const resumable = !!search && (job.state === 'stopped' || job.state === 'failed');
          const page = search ? `#/run/${search.run_id}` : `#/collection/${job.id}`;
          return (
            <div className={`line ${job.state === 'failed' ? 'problem' : ''}`} key={job.id}>
              <div className="grow">
                <span className="name">{name}</span> <strong>{words.headline}</strong>
                {words.detail && <span> · {words.detail}</span>}
                {job.state !== 'queued' && job.state !== 'waiting' && <span className="muted"> · {costSoFar(job)}</span>}
                {state.errors[subject(job)] && <span className="error" role="alert"> {state.errors[subject(job)]}</span>}
                {words.bar && <Bar value={words.bar} label={`${name}: ${words.headline}`} />}
              </div>
              <div className="row">
                {!ended(job) && <a href={page}>View progress</a>}
                {!ended(job) && (
                  <button type="button" aria-label={`Stop ${name}`} disabled={words.stopping || !words.canStop}
                          onClick={() => void jobs.stop(job)}>Stop</button>
                )}
                {resumable && (
                  <button type="button" aria-label={`Resume ${name}`} onClick={() => void jobs.resume(search.run_id, name, search)}>Resume</button>
                )}
                {ended(job) && job.charge_unknown > 0 && <a href={page}>Unclear charges</a>}
                {job.state === 'done' && search && <a href={`#/results/${search.run_id}`}>View results</a>}
                {ended(job) && job.kind === 'collect' && <a href={page}>{job.sample ? 'View sample' : 'View collection'}</a>}
                {ended(job) && (
                  <button type="button" className="link" aria-label={`Dismiss ${name}`} onClick={() => jobs.dismiss(job.id)}>Dismiss</button>
                )}
              </div>
            </div>
          );
        })}
      </div>
    </section>
  );
}
