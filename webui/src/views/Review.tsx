import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { api, ApiError, newKey, type Review as ReviewData } from '../api';
import { useJobs, useLoad, useRestoreScroll, useSession, type ReviewMemory } from '../context';
import { applyNewReview, estimate, missing, noChoices, startBody, type Choices, type Missing } from '../review';
import { go } from '../router';
import { Group, Heading, Problem, Tag } from '../ui';
import { number, plural, unread } from '../words';

function Radio({ name, checked, onChange, title, note }: {
  name: string; checked: boolean; onChange: () => void; title: string; note: string;
}) {
  return (
    <label className="option">
      <input type="radio" name={name} checked={checked} onChange={onChange} />
      <span><b>{title}</b><small>{note}</small></span>
    </label>
  );
}

function Sources({ review }: { review: ReviewData }) {
  return (
    <>
      {review.source?.awards.map((award) => {
        const partial = award.editions.filter((e) => e.state === 'partial').length;
        return (
          <Group key={award.id} id={`review:${review.id}:${award.id}`} initial={false} summary={
            <>
              <b className="grow">{award.name}</b>
              <span className="muted">{plural(award.editions.length, 'edition')}</span>
              {partial > 0 && <Tag kind="caution">{partial} partial</Tag>}
            </>
          }>
            <ul className="editions">
              {award.editions.map((e) => (
                <li key={e.key}>
                  <b>{e.label}</b> · {plural(e.sites, 'website')} in this edition
                  {!!e.failed_pages && ` · ${unread(e.failed_pages)}`}
                </li>
              ))}
            </ul>
          </Group>
        );
      })}
    </>
  );
}

function Summary({ review }: { review: ReviewData }) {
  const { counts } = review;
  const parts: [number, string][] = [
    [counts.new, 'new'],
    [counts.reuse, `reused, checked in the last ${plural(review.reuse_days, 'day')}`],
    [counts.outdated, `older than ${plural(review.reuse_days, 'day')}`],
    [counts.retry, 'failed or unfinished before'],
  ];
  const more = review.unusable_count - review.unusable.length;
  const unreadPages = review.source?.awards.flatMap((a) => a.editions)
    .reduce((n, e) => n + (e.failed_pages ?? 0), 0) ?? 0;
  return (
    <div className="box">
      <h2>{plural(review.total, 'unique website')}</h2>
      <div className="kpi">
        {parts.filter(([n]) => n > 0).map(([n, words]) => <div key={words}><b>{number(n)}</b><span>{words}</span></div>)}
      </div>
      {review.repeated > 0 && (
        <p>{plural(review.repeated, 'repeated link was', 'repeated links were')} combined. Each website is counted once{review.source ? ', with all its sources' : ''}.</p>
      )}
      {unreadPages > 0 && <p>{plural(unreadPages, 'page')} couldn’t be read. The websites found are included.</p>}
      {review.blocked > 0 && <p>{plural(review.blocked, 'link was', 'links were')} left out: shops, social media and bookstores aren’t visited.</p>}
      {review.unusable_count > 0 && (
        <details>
          <summary>{plural(review.unusable_count, 'line')} couldn’t be used</summary>
          <ul>{review.unusable.map((u) => <li key={u.line}>Line {u.line}: {u.text || '(empty)'}</li>)}</ul>
          {more > 0 && <p>And {number(more)} more.</p>}
        </details>
      )}
      <div className="row">
        <a className="button" href={`/api/reviews/${encodeURIComponent(review.id)}/websites.csv`} download>Save website list</a>
        <small>Saves the website links, not contacts.</small>
      </div>
    </div>
  );
}

function Form({ review, memory, replace }: { review: ReviewData; memory: ReviewMemory; replace: (next: ReviewData) => void }) {
  const session = useSession();
  const [, redraw] = useState(0);
  const [error, setError] = useState<string>();
  const [cancelling, setCancelling] = useState(false);
  const busy = useJobs().pending.some((p) => p.key === review.id);
  const [focusFirst, setFocusFirst] = useState(0);
  const form = useRef<HTMLFormElement>(null);
  const { choices } = memory;
  const problems: Missing = memory.attempted ? missing(review, choices) : {};
  const cost = estimate(review, choices);

  const choose = (change: Partial<Choices>) => {
    memory.choices = { ...memory.choices, ...change };
    setError(undefined);
    redraw((n) => n + 1);
  };

  useLayoutEffect(() => {
    if (!focusFirst) return;
    const group = form.current?.querySelector<HTMLElement>('.invalid');
    group?.scrollIntoView({ block: 'center' });
    group?.querySelector<HTMLElement>('input, a')?.focus({ preventScroll: true });
  }, [focusFirst]);

  async function start() {
    if (session.starting.has(review.id)) return;
    if (Object.keys(missing(review, memory.choices)).length) {
      memory.attempted = true;
      setFocusFirst((n) => n + 1);
      redraw((n) => n + 1);
      return;
    }
    session.starting.add(review.id);
    memory.key ??= newKey();
    memory.changed = undefined;
    setError(undefined);
    session.jobs.addPending(review.id, review.file_name);
    const from = location.hash;
    try {
      const { run_id, job } = await api.startReview(review.id, startBody(review, memory.choices), memory.key);
      session.jobs.removePending(review.id);
      session.jobs.adopt({ ...job, file_name: job.file_name ?? review.file_name });
      session.reviews.delete(review.id);
      session.data.delete(`review:${review.id}`);
      session.data.delete('reviews');
      if (session.tabs.find === from) delete session.tabs.find;
      if (location.hash === from) go(`#/run/${run_id}`);
    } catch (failure) {
      session.jobs.removePending(review.id);
      if (!(failure instanceof ApiError)) throw failure;
      if (!failure.lost) memory.key = undefined;
      const next = (failure.data as { review?: ReviewData } | null)?.review;
      if (failure.status === 409 && next) {
        const applied = applyNewReview(review, next, memory.choices, true);
        memory.choices = applied.choices;
        memory.changed = applied.message;
        memory.review = next;
        replace(next);
      } else {
        setError(failure.message);
        redraw((n) => n + 1);
      }
    } finally {
      session.starting.delete(review.id);
    }
  }

  async function cancel() {
    setCancelling(true);
    const from = location.hash;
    try {
      await api.cancelReview(review.id);
    } catch (failure) {
      if (!(failure instanceof ApiError && failure.status === 404)) {
        setError(failure instanceof Error ? failure.message : 'Something went wrong.');
        setCancelling(false);
        return;
      }
    }
    session.reviews.delete(review.id);
    session.data.delete(`review:${review.id}`);
    session.data.delete('reviews');
    if (session.tabs.find === from) delete session.tabs.find;
    if (location.hash === from) go(review.source ? '#/awards' : '#/find');
  }

  const chosen = new Set(choices.urls);
  const toggle = (url: string, on: boolean) => choose({ urls: on ? [...choices.urls, url] : choices.urls.filter((u) => u !== url) });
  const noKey = !review.key.configured || review.key.state === 'rejected';

  return (
    <form ref={form} onSubmit={(e) => { e.preventDefault(); void start(); }} noValidate>
      {memory.changed && <div className="note caution" role="alert">{memory.changed}</div>}
      <Summary review={review} />
      <Sources review={review} />

      {review.outdated.length > 0 && (
        <fieldset className={problems.refresh ? 'invalid' : ''} aria-describedby={problems.refresh ? 'need-refresh' : undefined}>
          <legend>{plural(review.outdated.length, 'website has', 'websites have')} an older result</legend>
          {problems.refresh && <p className="error" id="need-refresh">{problems.refresh}</p>}
          <Radio name="refresh" checked={choices.refresh === 'all'} onChange={() => choose({ refresh: 'all' })}
                 title="Refresh all" note="Visit them again and ask Claude again. This costs money." />
          <Radio name="refresh" checked={choices.refresh === 'choose'} onChange={() => choose({ refresh: 'choose' })}
                 title="Choose websites" note="Refresh only the ones you tick." />
          <Radio name="refresh" checked={choices.refresh === 'none'} onChange={() => choose({ refresh: 'none' })}
                 title="Reuse all" note="Keep the saved results. No new Claude cost for these." />
          {choices.refresh === 'choose' && (
            <ul className="picks">
              {review.outdated.map((site) => (
                <li key={site.url}>
                  <label className="option">
                    <input type="checkbox" checked={chosen.has(site.url)} onChange={(e) => toggle(site.url, e.target.checked)} />
                    <span>{site.url}<small>{site.age_days === null ? 'Age unknown' : `Checked ${plural(site.age_days, 'day')} ago`}</small></span>
                  </label>
                </li>
              ))}
            </ul>
          )}
        </fieldset>
      )}

      {review.charge_unknown.length > 0 && (
        <fieldset className={problems.ask ? 'invalid' : ''} aria-describedby={problems.ask ? 'need-ask' : undefined}>
          <legend>Claude may already have charged you for {plural(review.charge_unknown.length, 'of these websites', 'of these websites')}</legend>
          {problems.ask && <p className="error" id="need-ask">{problems.ask}</p>}
          <p>A request was sent and its answer was lost.</p>
          <ul className="picks">{review.charge_unknown.map((url) => <li key={url}>{url}</li>)}</ul>
          <Radio name="ask" checked={choices.askAgain === true} onChange={() => choose({ askAgain: true })}
                 title="Ask Claude again" note="This may cost again." />
          <Radio name="ask" checked={choices.askAgain === false} onChange={() => choose({ askAgain: false })}
                 title="Leave them out" note="They are not sent to Claude in this search." />
        </fieldset>
      )}

      <div className="box">
        <h2>Cost</h2>
        {cost.amount && <p className="amount">{cost.amount}</p>}
        <p>{cost.note}</p>
        {noKey && (
          <div className={`note caution ${problems.key ? 'invalid' : ''}`}>
            <span>{review.key.configured ? 'Anthropic refused your saved Claude key.' : 'A search needs your Claude key.'}</span>
            <a className="button" href="#/settings">Go to Settings</a>
          </div>
        )}
        <Problem error={error} />
        {problems.key && <p className="error" role="alert">{problems.key}</p>}
        {(problems.refresh || problems.ask) && <p className="error" role="alert">Make the choice outlined above first.</p>}
        {cancelling && <p role="status">Cancelling…</p>}
        <div className="row actions">
          <button type="button" className="link" disabled={cancelling || busy} onClick={() => void cancel()}>Cancel review</button>
          <button type="submit" className="primary" aria-busy={busy}>{busy ? 'Starting…' : 'Find contacts'}</button>
        </div>
      </div>
    </form>
  );
}

function sourceNote(review: ReviewData): string {
  const awards = review.source?.awards ?? [];
  const editions = awards.reduce((n, a) => n + a.editions.length, 0);
  return `From ${plural(awards.length, 'award')} · ${plural(editions, 'edition')}`;
}

export function Review({ id }: { id: string }) {
  const session = useSession();
  const loaded = useLoad(`review:${id}`, () => api.review(id));
  let memory = session.reviews.get(id);
  if (!memory) {
    memory = { choices: noChoices, attempted: false };
    session.reviews.set(id, memory);
  }
  const gone = loaded.error?.status === 404;
  const review = gone ? undefined : loaded.data;
  // Checked before the form is drawn, so it never shows a choice that has grown.
  if (review && memory.review?.stamp !== review.stamp) {
    if (memory.review) {
      const applied = applyNewReview(memory.review, review, memory.choices, false);
      memory.choices = applied.choices;
      memory.changed = applied.message;
    }
    memory.review = review;
  }
  useRestoreScroll(!!review);
  useEffect(() => {
    if (!gone) return;
    session.reviews.delete(id);
    if (session.tabs.find === `#/review/${id}`) delete session.tabs.find;
  }, [gone, id, session]);
  return (
    <>
      <Heading note={review && (review.source ? sourceNote(review) : review.file_name)}>
        {review?.source ? 'Review websites' : 'Check your list'}
      </Heading>
      {gone && (
        <div className="box">
          <p>This list is no longer waiting. It may have been started or cancelled.</p>
          <a className="button primary" href="#/find">Back to Find contacts</a>
        </div>
      )}
      {!gone && <Problem error={loaded.error} retry={loaded.reload} />}
      {!review && !loaded.error && <p>Loading…</p>}
      {review && <Form key={review.id} review={review} memory={memory} replace={loaded.set} />}
    </>
  );
}
