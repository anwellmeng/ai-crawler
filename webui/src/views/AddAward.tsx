import { useEffect, type FormEvent } from 'react';
import { api, ApiError } from '../api';
import { keyFor, sameSite } from '../adding';
import { useJobs, useLoad, useMemoryChanges, useRestoreScroll, useSession } from '../context';
import { go } from '../router';
import { BackToLibrary, Heading, Problem, Tag } from '../ui';
import { DISCOVERY_WORDS, NOTHING_WORDS } from '../words';

const CREATING = 'discovery:new';

/** The awards this person has started to add and not saved. */
export function Adding() {
  const session = useSession();
  const { version, jobs } = useJobs();
  const loaded = useLoad('discoveries', api.discoveries, version);
  const list = loaded.data?.discoveries ?? [];
  // One that is being read and isn't followed yet: ask, so that it is.
  const unfollowed = list.some((d) => d.state === 'working' && !jobs.some((j) => j.kind === 'discover' && j.discovery_id === d.id));
  useEffect(() => { if (unfollowed) session.jobs.poke(); }, [unfollowed, session]);
  return (
    <>
      <Problem error={loaded.error} retry={loaded.reload} />
      {list.length > 0 && (
        <section aria-label="Awards you're adding">
          <h2>Awards you’re adding</h2>
          <ul className="box list adding">
            {list.map((item) => (
              <li className="item" key={item.id}>
                <div className="grow"><b>{item.name}</b><small>{item.url}</small></div>
                <Tag kind={item.state === 'question' || item.state === 'stopped' ? 'caution'
                  : item.state === 'failed' ? 'bad' : item.state === 'result' ? 'good' : ''}>
                  {item.job?.outcome === 'nothing' && item.state !== 'working' ? NOTHING_WORDS : DISCOVERY_WORDS[item.state]}
                </Tag>
                <a className="button" href={`#/add/${item.id}`} aria-label={`Open ${item.name}`}>Open</a>
              </li>
            ))}
          </ul>
        </section>
      )}
    </>
  );
}

export function AddAward() {
  const session = useSession();
  const memory = session.adding;
  useMemoryChanges();
  const loaded = useLoad('awards', api.awards);
  const busy = session.starting.has(CREATING);
  const existing = sameSite(loaded.data?.awards ?? [], memory.draft.url);
  useRestoreScroll(true);

  const type = (field: 'name' | 'url', value: string) => {
    memory.draft[field] = value;
    memory.formError = '';
    session.changed();
  };

  async function send(event: FormEvent) {
    event.preventDefault();
    if (session.starting.has(CREATING)) return;
    const body = { name: memory.draft.name.trim(), url: memory.draft.url.trim() };
    if (!body.name || !body.url) {
      memory.formError = !body.name ? 'Give the award a name.' : 'Paste the address of a winners page.';
      session.changed();
      return;
    }
    const from = location.hash;
    session.starting.add(CREATING);
    memory.formError = '';
    session.jobs.addPending(CREATING, body.name);
    session.changed();
    try {
      const view = await api.addAward(body, keyFor(memory, CREATING, body));
      memory.keys.delete(CREATING);
      // What was typed since the press stays.
      if (memory.draft.name.trim() === body.name && memory.draft.url.trim() === body.url) {
        memory.draft = { name: '', url: '' };
      }
      session.data.set(`discovery:${view.id}`, view);
      session.data.delete('discoveries');
      session.jobs.removePending(CREATING);
      if (view.job) session.jobs.adopt(view.job);
      if (session.tabs.awards === from) session.tabs.awards = `#/add/${view.id}`;
      if (location.hash === from) go(`#/add/${view.id}`);
    } catch (failure) {
      session.jobs.removePending(CREATING);
      if (!(failure instanceof ApiError)) throw failure;
      if (!failure.lost) memory.keys.delete(CREATING);
      else session.jobs.poke();
      memory.formError = failure.message;
    } finally {
      session.starting.delete(CREATING);
      session.changed();
    }
  }

  return (
    <>
      <Heading note="The app reads a few of the award’s pages and shows you a sample of what it would collect.">Add an award</Heading>
      <BackToLibrary />
      <form className="box" onSubmit={(e) => void send(e)} noValidate>
        <label>Award name
          <input type="text" value={memory.draft.name} maxLength={80} autoComplete="off" onChange={(e) => type('name', e.target.value)} />
        </label>
        <label>Winners page
          <input type="url" value={memory.draft.url} maxLength={2000} autoComplete="off" spellCheck={false}
                 aria-describedby="url-help" onChange={(e) => type('url', e.target.value)} />
        </label>
        <p className="small" id="url-help">Paste a page that lists winners, finalists or books, not the home page.</p>
        {existing && (
          <div className="note caution" role="status">
            The library already has an award on this site: {existing.name}. You can still add this one.
          </div>
        )}
        <p className="small">No Claude charge. Nothing is shared until you approve it.</p>
        {memory.formError && <p className="error" role="alert">{memory.formError}</p>}
        <div className="row actions">
          <button type="submit" className="primary" aria-busy={busy}>{busy ? 'Starting…' : 'Check award page'}</button>
        </div>
      </form>
    </>
  );
}
