import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { api, onUnauthorized, type Me } from './api';
import { Activity } from './Activity';
import icon from './icon.svg';
import { Session, SessionContext, useJobs, useSession } from './context';
import { isPlacing, keepFocus } from './focus';
import { parse, subscribeHash, TABS } from './router';
import { AddAward } from './views/AddAward';
import { Awards } from './views/Awards';
import { Choose } from './views/Choose';
import { Collection } from './views/Collection';
import { Discovery } from './views/Discovery';
import { Find } from './views/Find';
import { Import } from './views/Import';
import { Results } from './views/Results';
import { Review } from './views/Review';
import { Run } from './views/Run';
import { Settings } from './views/Settings';

const RETURN = 'ac.return';
function rememberReturn() {
  try {
    if (parse(location.hash).view !== 'find') sessionStorage.setItem(RETURN, location.hash);
  } catch { /* sign-in then lands on the first page */ }
}
function takeReturn() {
  try {
    const hash = sessionStorage.getItem(RETURN);
    sessionStorage.removeItem(RETURN);
    if (hash?.startsWith('#/') && !location.hash) history.replaceState(null, '', hash);
  } catch { /* nothing remembered */ }
}

function Shell() {
  const session = useSession();
  const hash = useSyncExternalStore(subscribeHash, () => location.hash);
  const route = parse(hash);
  const header = useRef<HTMLElement>(null);
  const { announcement } = useJobs();

  useEffect(() => {
    session.jobs.start();
    // Saved before React redraws, while the old page is still there.
    let last = location.hash;
    const leave = () => {
      session.scroll.set(last, window.scrollY);
      last = location.hash;
      session.focusHeading = true;
    };
    // The browser counts something under the sticky header as visible; move it out.
    // Keyboard only, so that nothing moves from under a mouse click.
    const uncover = (event: FocusEvent) => {
      const target = event.target as HTMLElement;
      if (isPlacing() || !header.current || !target.closest('main') || !target.matches(':focus-visible')) return;
      const tools = document.querySelector('main .tools');
      const footer = document.querySelector('main .footer');
      let top = header.current.getBoundingClientRect().bottom;
      if (tools && !tools.contains(target)) top = Math.max(top, tools.getBoundingClientRect().bottom);
      const box = target.getBoundingClientRect();
      const hidden = box.top - top - 8;
      if (hidden < 0) window.scrollBy(0, hidden);
      else if (footer && !footer.contains(target)) {
        const below = box.bottom - footer.getBoundingClientRect().top + 8;
        // Only as far as it stays clear of what is above.
        if (below > 0 && footer.getBoundingClientRect().height) window.scrollBy(0, Math.min(below, hidden));
      }
    };
    document.addEventListener('focusin', uncover);
    // A file dropped beside the drop area must not replace the page.
    const keep = (event: Event) => event.preventDefault();
    // popstate, not hashchange: it comes at once, before anything can redraw.
    window.addEventListener('popstate', leave);
    window.addEventListener('dragover', keep);
    window.addEventListener('drop', keep);
    return () => {
      session.jobs.dispose();
      window.removeEventListener('popstate', leave);
      document.removeEventListener('focusin', uncover);
      window.removeEventListener('dragover', keep);
      window.removeEventListener('drop', keep);
    };
  }, [session]);

  // The sticky header must never cover what is focused or scrolled to.
  useEffect(() => {
    const element = header.current;
    if (!element || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(() => {
      document.documentElement.style.setProperty('--head', `${element.offsetHeight}px`);
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  if (route.view !== 'results' || route.id) session.tabs[route.tab] = hash || '#/find';

  return (
    <>
      <header ref={header}>
        <div className="wrap bar">
          <span className="logo"><img src={icon} alt="" width={28} height={28} />Author Crawler</span>
          <nav aria-label="Main">
            {TABS.map(({ tab, label }) => (
              <a key={tab} href={`#/${tab}`} aria-current={route.tab === tab ? 'page' : undefined}
                 onClick={(event) => {
                   if (event.metaKey || event.ctrlKey || event.shiftKey) return;
                   event.preventDefault();
                   // The same tab again goes to its first page; another tab to where it was left.
                   if (route.tab === tab) session.scroll.delete(`#/${tab}`);
                   location.hash = (route.tab !== tab && session.tabs[tab]) || `#/${tab}`;
                 }}>{label}</a>
            ))}
          </nav>
        </div>
        <Activity />
      </header>
      <p className="sr-only" role="status" aria-live="polite">{announcement}</p>
      <main className="wrap" key={hash}>
        {route.view === 'find' && <Find />}
        {route.view === 'review' && route.id && <Review id={route.id} />}
        {route.view === 'run' && route.id && <Run id={route.id} />}
        {route.view === 'awards' && <Awards />}
        {route.view === 'choose' && <Choose />}
        {route.view === 'import' && <Import />}
        {route.view === 'add' && (route.id ? <Discovery id={route.id} /> : <AddAward />)}
        {route.view === 'collection' && route.id && <Collection id={route.id} />}
        {route.view === 'results' && <Results id={route.id} />}
        {route.view === 'settings' && <Settings />}
      </main>
    </>
  );
}

type Auth =
  | { kind: 'checking' }
  | { kind: 'in'; session: Session }
  | { kind: 'out'; message: string }
  | { kind: 'unreachable'; message: string };

export function App() {
  const [auth, setAuth] = useState<Auth>({ kind: 'checking' });

  const [signOutError, setSignOutError] = useState('');

  useEffect(() => keepFocus(document.getElementById('root') ?? document.body), []);

  const signOut = useCallback(async () => {
    setSignOutError('');
    try {
      await api.logout();
    } catch (failure) {
      setSignOutError(failure instanceof Error ? failure.message : 'Signing out failed.');
      return;
    }
    try { sessionStorage.clear(); } catch { /* nothing kept */ }
    history.replaceState(null, '', location.pathname);
    setAuth({ kind: 'out', message: "You've signed out." });
  }, []);

  const check = useCallback(() => {
    setAuth({ kind: 'checking' });
    api.me().then((me: Me) => {
      takeReturn();
      setAuth({ kind: 'in', session: new Session(me, () => void signOut()) });
    }, (failure: { status?: number; message: string }) => {
      if (failure.status !== 401) {
        setAuth({ kind: 'unreachable', message: failure.message });
        return;
      }
      rememberReturn();
      const refused = new URLSearchParams(location.search).get('signin') === 'refused';
      setAuth({ kind: 'out', message: refused ? "This Google account isn't approved for Author Crawler." : '' });
    });
  }, [signOut]);

  useEffect(() => {
    history.scrollRestoration = 'manual';
    onUnauthorized(() => {
      setAuth((now) => {
        if (now.kind !== 'in') return now;
        rememberReturn();
        return { kind: 'out', message: "You've been signed out." };
      });
    });
    check();
  }, [check]);

  if (auth.kind === 'in') {
    return (
      <SessionContext.Provider value={auth.session}>
        <Shell />
        {signOutError && <div className="toast note bad" role="alert">{signOutError}
          <button type="button" onClick={() => setSignOutError('')}>Close</button></div>}
      </SessionContext.Provider>
    );
  }
  return (
    <main className="wrap signed-out">
      <h1>Author Crawler</h1>
      {auth.kind === 'checking' && <p>Loading…</p>}
      {auth.kind === 'unreachable' && (
        <div className="box"><p role="alert">{auth.message}</p>
          <button type="button" className="primary" onClick={check}>Try again</button></div>
      )}
      {auth.kind === 'out' && (
        <div className="box">
          {auth.message && <p role="alert">{auth.message}</p>}
          <p>Sign in to find contact addresses for your list of authors.</p>
          <a className="button primary" href="/auth/start">Sign in with Google</a>
        </div>
      )}
    </main>
  );
}
