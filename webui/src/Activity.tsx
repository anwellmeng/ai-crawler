// One line under the tabs for each search that is going, or has just ended.
import { useJobs, useSession } from './context';
import { Bar } from './ui';
import { costSoFar, describeJob, ended, runName } from './words';

export function Activity() {
  const { jobs } = useSession();
  const state = useJobs();
  const pending = new Set(state.pending.map((p) => p.key));
  const shown = state.jobs.filter((job) => !pending.has(job.run_id) && !(ended(job) && state.dismissed.includes(job.id)));
  const orphanErrors = Object.entries(state.errors).filter(([run]) => !shown.some((job) => job.run_id === run));
  if (!shown.length && !state.pending.length && !state.lost && !orphanErrors.length) return null;
  return (
    <section className="activity" aria-label="Your searches">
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
          const name = runName(job);
          const resumable = job.state === 'stopped' || job.state === 'failed';
          return (
            <div className={`line ${job.state === 'failed' ? 'problem' : ''}`} key={job.id}>
              <div className="grow">
                <span className="name">{name}</span> <strong>{words.headline}</strong>
                {words.detail && <span> · {words.detail}</span>}
                {job.state !== 'queued' && job.state !== 'waiting' && <span className="muted"> · {costSoFar(job)}</span>}
                {state.errors[job.run_id] && <span className="error" role="alert"> {state.errors[job.run_id]}</span>}
                {words.bar && <Bar value={words.bar} label={`${name}: ${words.headline}`} />}
              </div>
              <div className="row">
                {!ended(job) && <a href={`#/run/${job.run_id}`}>View progress</a>}
                {!ended(job) && (
                  <button type="button" aria-label={`Stop ${name}`} disabled={words.stopping || !words.canStop}
                          onClick={() => void jobs.stop(job)}>Stop</button>
                )}
                {resumable && (
                  <button type="button" aria-label={`Resume ${name}`} onClick={() => void jobs.resume(job.run_id, name, job)}>Resume</button>
                )}
                {ended(job) && job.charge_unknown > 0 && <a href={`#/run/${job.run_id}`}>Unclear charges</a>}
                {job.state === 'done' && <a href={`#/results/${job.run_id}`}>View results</a>}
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
