// Addresses after "#", so Back works and a reload stays where it was.
export type Tab = 'find' | 'results' | 'settings';
export interface Route { tab: Tab; view: 'find' | 'review' | 'run' | 'results' | 'settings'; id: string | null }

export const TABS: { tab: Tab; label: string }[] = [
  { tab: 'find', label: 'Find contacts' },
  { tab: 'results', label: 'Results' },
  { tab: 'settings', label: 'Settings' },
];

export function parse(hash: string): Route {
  const [view = '', id = ''] = hash.replace(/^#\/?/, '').split('/');
  const clean = /^[\w-]{1,100}$/.test(id) ? id : null;
  if (view === 'review' && clean) return { tab: 'find', view, id: clean };
  if (view === 'run' && clean) return { tab: 'find', view, id: clean };
  if (view === 'results') return { tab: 'results', view, id: clean };
  if (view === 'settings') return { tab: 'settings', view, id: null };
  return { tab: 'find', view: 'find', id: null };
}

export const go = (hash: string) => { location.hash = hash; };
