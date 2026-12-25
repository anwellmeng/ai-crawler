// @vitest-environment jsdom
import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { App } from '../src/App';
import { job, review, run, service } from './fixtures';

const base = {
  'GET /api/me': { body: { name: 'Ann', email: 'ann@people.example' } },
  'GET /api/key': { body: { configured: true, state: 'active', set_at: '2026-12-25T10:00:00Z' } },
  'GET /api/settings': { body: { reuse_days: 180, time_zone: 'UTC' } },
  'GET /api/reviews': { body: { reviews: [] } }, 'GET /api/runs': { body: { runs: [] } }, 'GET /api/jobs': { body: { jobs: [] } },
};
const older = review({ counts: { new: 8, reuse: 0, outdated: 2, retry: 0 }, outdated: [{ url: 'https://old.example', age_days: 200 }, { url: 'https://older.example', age_days: null }] });
const START = 'POST /api/reviews/r1/start';

beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
  window.scrollTo = vi.fn() as typeof window.scrollTo;
  window.scrollBy = vi.fn() as typeof window.scrollBy;
  Element.prototype.scrollIntoView = vi.fn();
  history.replaceState(null, '', '/');
});
afterEach(cleanup);
const open = (hash: string) => { history.replaceState(null, '', `/${hash}`); return render(<App />); };
const press = () => screen.findByRole('button', { name: 'Find contacts' });

it('starts one search for a double click', async () => {
  const s = service({ ...base, 'GET /api/reviews/r1': { body: review() }, [START]: 'never' });
  open('#/review/r1');
  const button = await press();
  await userEvent.dblClick(button);
  button.click();
  expect(s.to(START)).toHaveLength(1);
  expect(screen.getAllByText('Starting…').length).toBeGreaterThan(0);      // before any reply
});

it('shows a missing choice where it is, and asks the service nothing', async () => {
  const s = service({ ...base, 'GET /api/reviews/r1': { body: older }, [START]: { status: 201, body: { run_id: 'run1', job: job({ starting: true }) } }, 'GET /api/runs/run1': { body: run() } });
  open('#/review/r1');
  await userEvent.click(await press());
  expect(s.to(START)).toHaveLength(0);
  const group = screen.getByRole('group', { name: /older result/ });
  expect(within(group).getByText('Choose what to do with the older results.')).toBeTruthy();
  expect(group.contains(document.activeElement)).toBe(true);
  await userEvent.click(within(group).getByLabelText(/Reuse all/));
  expect(within(group).queryByText('Choose what to do with the older results.')).toBeNull();
  await userEvent.click(await press());
  expect(s.to(START)[0]?.body).toEqual({ seen: 's1', refresh: 'none', ask_again: null });
  await waitFor(() => expect(location.hash).toBe('#/run/run1'));
});

it('shows a list that changed instead of starting it', async () => {
  const s = service({ ...base, 'GET /api/reviews/r1': { body: review() }, [START]: { status: 409, body: { detail: 'changed', review: { ...older, stamp: 's2' } } } });
  open('#/review/r1');
  await userEvent.click(await press());
  expect((await screen.findByText(/nothing was started/)).textContent).toMatch(/new: 10 before, 8 now/);
  expect(location.hash).toBe('#/review/r1');
  expect(screen.getByRole('group', { name: /older result/ })).toBeTruthy();
  expect(s.to(START)).toHaveLength(1);
});

it('drops "Refresh all" when a new reuse age makes more websites old', async () => {
  let now = older;
  const s = service({ ...base, 'GET /api/reviews/r1': () => ({ body: now }), 'PUT /api/settings': () => {
    now = { ...older, stamp: 's2', reuse_days: 30, counts: { new: 5, reuse: 0, outdated: 5, retry: 0 }, outdated: Array.from({ length: 5 }, (_, i) => ({ url: `https://n${i}.example`, age_days: 40 })) };
    return { body: { reuse_days: 30, time_zone: 'UTC' } };
  } });
  open('#/review/r1');
  await userEvent.click(await screen.findByLabelText(/Refresh all/));
  await userEvent.click(screen.getByRole('link', { name: 'Settings' }));
  const days = await screen.findByLabelText(/Reuse a result/);
  await userEvent.clear(days);
  await userEvent.type(days, '30');
  await userEvent.click(screen.getByRole('button', { name: 'Save settings' }));
  await screen.findByText('Settings saved.');
  await userEvent.click(screen.getByRole('link', { name: 'Find contacts' }));
  await screen.findByText(/5 websites have an older result/);
  expect((screen.getByLabelText(/Refresh all/) as HTMLInputElement).checked).toBe(false);
  await screen.findByText(/This list changed since you looked/);
  expect(s.calls.filter((c) => c.method === 'POST')).toHaveLength(0);
});

it('goes to sign-in on a 401 and comes back to the same place', async () => {
  let known = true;
  service({ ...base, 'GET /api/me': () => (known ? base['GET /api/me'] : { status: 401 }), 'GET /api/reviews/r1': () => (known ? { body: review() } : { status: 401, body: {} }), 'GET /api/runs': () => (known ? { body: { runs: [] } } : { status: 401, body: {} }) });
  const first = open('#/review/r1');
  await press();
  known = false;
  await userEvent.click(screen.getByRole('link', { name: 'Results' }));
  expect(await screen.findByText("You've been signed out.")).toBeTruthy();
  first.unmount();
  known = true;
  open('');
  await waitFor(() => expect(location.hash).toBe('#/results'));
});

it('sends the key once and keeps it nowhere', async () => {
  const secret = 'sk-ant-api03-made-up-key-for-a-test';
  const s = service({ ...base, 'PUT /api/key': { body: { configured: true, state: 'active', set_at: '2026-12-25T10:00:00Z' } } });
  open('#/settings');
  const field = (await screen.findByLabelText(/Claude API key/)) as HTMLInputElement;
  await userEvent.type(field, secret);
  await userEvent.click(screen.getByRole('button', { name: 'Replace key' }));
  await screen.findByText('Key saved.');
  expect(s.to('PUT /api/key').map((c) => c.body)).toEqual([{ key: secret }]);
  expect(field.value).toBe('');
  expect(document.documentElement.innerHTML + JSON.stringify({ ...localStorage }) + JSON.stringify({ ...sessionStorage }) + location.href).not.toContain(secret);
});

it('shows what strangers wrote as text', async () => {
  const bad = '<img src=x onerror=alert(1)>';
  const site = { url: `https://${bad}`, status: 'ok', note: bad, checked_on: '2026-12-25', contact_links: ['javascript:alert(1)'],
                 addresses: [{ address: `${bad}@x.example`, type: 'author', state: 'eligible', page: bad }], sources: [{ source_url: bad, source_award: bad }] };
  service({ ...base, 'GET /api/runs': { body: { runs: [run({ name: bad, state: 'finished' })] } },
            'GET /api/runs/run1/results': { body: { run: run({ name: bad }), unchecked_domains: 0, websites: [site], counts: { recipients: { eligible: 1 } } } } });
  open('#/results/run1');
  await screen.findByText(`${bad}@x.example`);
  expect(document.querySelector('main img')).toBeNull();
  expect([...document.querySelectorAll('a')].some((a) => a.href.startsWith('javascript'))).toBe(false);
});
