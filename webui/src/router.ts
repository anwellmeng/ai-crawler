// Addresses after "#", so Back works and a reload stays where it was.
export type Tab = 'find' | 'awards' | 'results' | 'settings';
export interface Route {
  tab: Tab;
  view: 'find' | 'review' | 'run' | 'awards' | 'choose' | 'collection' | 'add' | 'import' | 'results' | 'settings';
  id: string | null }

export const TABS: { tab: Tab; label: string }[] = [
  { tab: 'find', label: 'Find contacts' },
  { tab: 'awards', label: 'Award library' },
  { tab: 'results', label: 'Results' },
  { tab: 'settings', label: 'Settings' },
];

export function parse(hash: string): Route {
  const [view = '', id = ''] = hash.replace(/^#\/?/, '').split('/');
  const clean = /^[\w-]{1,100}$/.test(id) ? id : null;
  if (view === 'review' && clean) return { tab: 'find', view, id: clean };
  if (view === 'run' && clean) return { tab: 'find', view, id: clean };
  if (view === 'awards') return { tab: 'awards', view, id: null };
  if (view === 'choose') return { tab: 'awards', view, id: null };
  if (view === 'import') return { tab: 'awards', view, id: null };
  if (view === 'add') return { tab: 'awards', view, id: clean };
  if (view === 'collection') return { tab: 'awards', view: clean ? view : 'awards', id: clean };
  if (view === 'results') return { tab: 'results', view, id: clean };
  if (view === 'settings') return { tab: 'settings', view, id: null };
  return { tab: 'find', view: 'find', id: null };
}

export const subscribeHash = (changed: () => void) => {
  window.addEventListener('hashchange', changed);
  return () => window.removeEventListener('hashchange', changed);
};

export const go = (hash: string) => { location.hash = hash; };
