// @vitest-environment jsdom
// Exports, 4.3: every ticked address goes to the preview, hidden ones too; a confirm that waits for mail
// domains, one that finds a change, and one lost on the way; downloads through fetch; previously exported.
import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Recipient, Results, Website } from '../src/api';
import { App } from '../src/App';
import { job, run, service, type Call } from './fixtures';

const base = {
  'GET /api/me': { body: { name: 'Ann', email: 'ann@people.example' } },
  'GET /api/key': { body: { configured: true, state: 'active', set_at: '2026-12-25T10:00:00Z' } },
  'GET /api/settings': { body: { reuse_days: 180, time_zone: 'UTC' } },
  'GET /api/reviews': { body: { reviews: [] } }, 'GET /api/jobs': { body: { jobs: [] } },
};
const finished = run({ state: 'finished', job: job({ state: 'done' }) });
const site = (name: string): Website => ({
  url: `https://${name}.example`, status: 'ok', note: '', checked_on: '2026-12-20', refused: false, retryable: false, failed: false,
  refreshing: false, refresh_error: null, contact_links: [], sources: [{ source_url: '', source_award: '' }],
  addresses: [{ address: `me@${name}.example`, type: 'author', state: 'eligible', page: null }],
});
const person = (address: string, change: Partial<Recipient> = {}): Recipient => ({
  address, type: 'author', publisher_possible: false, sites: [`https://${address.split('@')[1]}`], excluded: false,
  selected_by_default: true, free_mail: false, previously_exported: null, ...change,
});
const results = (recipients: Recipient[]): Results => ({
  run: finished, unchecked_domains: 0, counts: { recipients: { eligible: recipients.length } }, actions: { retry: 0, refresh: 0 },
  websites: [site('a'), site('b'), site('c')], recipients,
});
const three = () => [person('me@a.example'), person('me@b.example', { type: 'rep' }), person('me@c.example')];
const preview = (change: Record<string, unknown> = {}) => ({
  id: 'p1', file_name: 'mailing-list-authors.csv', total: 3, authors: 2, reps: 1, publisher_possible: 0, again: 0,
  not_included: { excluded: 0, exported_before: 0, unticked: 0 },
  blocked: { listed: 0, dead: 0, unverified: 0, repeat: 0 }, ...change,
});
const made = { id: 'e1', file_name: 'mailing-list-authors.csv', written: 3, created_at: '2026-12-26T10:00:00Z', available: true };

function answers(more: Record<string, unknown>, found: (n: number) => Results = () => results(three())) {
  return { ...base, 'GET /api/runs': { body: { runs: [finished] } },
           'GET /api/runs/run1/results': (_c: Call, n: number) => ({ body: found(n) }),
           'GET /api/runs/run1/exports': { body: { exports: [] } }, ...more } as Parameters<typeof service>[0];
}

/** fetch answers a file for paths ending in .csv or /file, else the fake service. */
function files(s: ReturnType<typeof service>, reply: (path: string) => Response) {
  const plain = globalThis.fetch;
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    if (path.endsWith('/file') || path.endsWith('.csv')) {
      s.calls.push({ method: 'GET', path, body: undefined, key: null });
      return reply(path);
    }
    return plain(input, init);
  }) as typeof fetch;
}
const csvReply = (name: string) => new Response('email,type\r\nme@a.example,author\r\n', {
  headers: { 'Content-Type': 'text/csv', 'Content-Disposition': `attachment; filename="${name}"` } });

let click: ReturnType<typeof vi.spyOn>;
beforeEach(() => {
  sessionStorage.clear();
  window.scrollTo = vi.fn() as typeof window.scrollTo;
  window.scrollBy = vi.fn() as typeof window.scrollBy;
  Element.prototype.scrollIntoView = vi.fn();
  URL.createObjectURL = vi.fn(() => 'blob:x') as typeof URL.createObjectURL;
  URL.revokeObjectURL = vi.fn();
  click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  history.replaceState(null, '', '/');
});
afterEach(() => { cleanup(); click.mockRestore(); vi.useRealTimers(); });
const open = async () => {
  history.replaceState(null, '', '/#/results/run1');
  render(<App />);
  await screen.findByText('https://a.example');
  await userEvent.click(screen.getByRole('button', { name: 'Mailing list' }));
};
const box = (address: string) => screen.getByRole('checkbox', { name: address }) as HTMLInputElement;
const exportButton = () => screen.getByRole('button', { name: 'Export mailing list…' });
const saved = () => click.mock.contexts.map((link) => (link as HTMLAnchorElement).download);

describe('exporting', () => {
  it('sends every ticked address, hidden ones too, and says what the file holds', async () => {
    const s = service(answers({ 'POST /api/runs/run1/export-preview': { body: preview({ total: 2, authors: 1, reps: 1, again: 1,
      not_included: { excluded: 0, exported_before: 0, unticked: 1 } }) } }));
    await open();
    await userEvent.click(box('me@c.example'));
    await userEvent.selectOptions(screen.getByLabelText('Type'), 'rep');           // me@a.example hidden, still ticked
    expect(screen.getByText('2 selected, 1 hidden by filters')).toBeTruthy();
    expect(screen.getByText(/Saves a CSV\. No email is sent\./)).toBeTruthy();
    expect(screen.queryByText(/Exporting comes with the next version/)).toBeNull();
    await userEvent.click(exportButton());
    await screen.findByText(/Export 2 addresses: 1 author, 1 agent or publicist\./);
    expect(s.to('POST /api/runs/run1/export-preview').map((c) => c.body)).toEqual([{ selection: ['me@a.example', 'me@b.example'] }]);
    expect(screen.getByText(/1 of them was exported before\./)).toBeTruthy();
    expect(screen.getByText(/Not included: 1 unticked\./)).toBeTruthy();
    expect(s.to('POST /api/exports')).toEqual([]);
  });

  it('asks for a tick first, sending nothing', async () => {
    const s = service(answers({}, () => results([person('me@a.example', { selected_by_default: false })])));
    await open();
    await userEvent.click(exportButton());
    expect(screen.getByText('Tick at least one address first.')).toBeTruthy();
    expect(s.to('POST /api/runs/run1/export-preview')).toEqual([]);
  });

  it('waits for mail domains, saves the file through fetch, unticks what went and fetches again', async () => {
    const s = service(answers({
      'POST /api/runs/run1/export-preview': { body: preview() },
      'POST /api/exports': (_c: Call, n: number) => (n === 1 ? { status: 202, body: { checking: 2 } } : { status: 201, body: made }),
    }, (n) => results(n === 1 ? three() : three().map((r) => (r.address === 'me@b.example' ? r
      : { ...r, previously_exported: { date: '2026-12-26' }, selected_by_default: false })))));
    files(s, () => csvReply(made.file_name));
    await open();
    await userEvent.click(box('me@b.example'));                                     // unticked: not in this export
    await userEvent.click(exportButton());
    await userEvent.click(await screen.findByRole('button', { name: 'Save CSV' }));
    await screen.findByText(/Checking mail domains: 2 domains left/);
    await screen.findByText(/Saved mailing-list-authors\.csv: 3 addresses\./, {}, { timeout: 4000 });
    expect(s.to('POST /api/exports').map((c) => c.body)).toEqual([{ preview: 'p1' }, { preview: 'p1' }]);
    expect(s.to('GET /api/exports/e1/file').length).toBe(1);
    expect(saved()).toEqual(['mailing-list-authors.csv']);
    await waitFor(() => expect(s.to('GET /api/runs/run1/results').length).toBe(2));
    await waitFor(() => expect(within(screen.getByRole('checkbox', { name: 'me@a.example' }).closest('li')!).getByText('Exported on: Dec 26, 2026')).toBeTruthy());
    expect([box('me@a.example').checked, box('me@b.example').checked, box('me@c.example').checked]).toEqual([false, false, false]);
  });

  it('shows the new numbers when something changed, and asks again with the same preview after a lost reply', async () => {
    const s = service(answers({
      'POST /api/runs/run1/export-preview': { body: preview() },
      'POST /api/exports': (_call: Call, n: number) => (n === 1 ? { status: 409, body: { detail: 'Something changed since the preview. Check the new numbers.', preview: preview({ id: 'p2', total: 2, authors: 1 }) } }
        : n === 2 ? 'lost' : { status: 201, body: made }),
    }));
    files(s, () => csvReply(made.file_name));
    await open();
    await userEvent.click(exportButton());
    await userEvent.click(await screen.findByRole('button', { name: 'Save CSV' }));
    await screen.findByText('Something changed since the preview. Check the new numbers.');
    expect(screen.getByText(/Export 2 addresses/)).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: 'Save CSV' }));
    await screen.findByRole('alert');
    await userEvent.click(screen.getByRole('button', { name: 'Save CSV' }));
    await screen.findByText(/Saved mailing-list-authors\.csv/);
    expect(s.to('POST /api/exports').map((c) => c.body)).toEqual([{ preview: 'p1' }, { preview: 'p2' }, { preview: 'p2' }]);
  });

  it('cancels without exporting', async () => {
    const s = service(answers({ 'POST /api/runs/run1/export-preview': { body: preview() } }));
    await open();
    await userEvent.click(exportButton());
    await userEvent.click(await screen.findByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('button', { name: 'Save CSV' })).toBeNull();
    expect(s.to('POST /api/exports')).toEqual([]);
  });

  it('closes the preview when a tick changes, so Save can\'t send what is no longer ticked', async () => {
    const s = service(answers({ 'POST /api/runs/run1/export-preview': { body: preview() } }));
    await open();
    await userEvent.click(exportButton());
    await screen.findByRole('button', { name: 'Save CSV' });
    await userEvent.click(box('me@b.example'));
    expect(screen.queryByRole('button', { name: 'Save CSV' })).toBeNull();
    await userEvent.click(exportButton());
    await screen.findByRole('button', { name: 'Save CSV' });
    expect(s.to('POST /api/runs/run1/export-preview').map((c) => c.body)).toEqual([
      { selection: ['me@a.example', 'me@b.example', 'me@c.example'] }, { selection: ['me@a.example', 'me@c.example'] }]);
    expect(s.to('POST /api/exports')).toEqual([]);
  });

  it('can\'t export while the search is going', async () => {
    service({ ...answers({}, () => ({ ...results(three()), run: run() })), 'GET /api/jobs': { body: { jobs: [job()] } }, 'GET /api/runs': { body: { runs: [run()] } } });
    await open();
    expect((exportButton() as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText(/Exporting is possible when the search ends\./)).toBeTruthy();
  });
});

describe('previously exported and earlier files', () => {
  it('says the date of your own, only the words for someone else\'s, and filters them', async () => {
    service(answers({}, () => results([person('me@a.example', { previously_exported: { date: '2026-12-20' }, selected_by_default: false }),
      person('me@b.example', { previously_exported: { date: null }, selected_by_default: false }), person('me@c.example')])));
    await open();
    expect(within(box('me@a.example').closest('li')!).getByText('Exported on: Dec 20, 2026')).toBeTruthy();
    const theirs = box('me@b.example').closest('li')!;
    expect(within(theirs).getByText('Previously exported')).toBeTruthy();
    expect(theirs.textContent).not.toMatch(/20\d\d/);
    expect([box('me@a.example').checked, box('me@b.example').checked, box('me@c.example').checked]).toEqual([false, false, true]);
    await userEvent.click(box('me@b.example'));                                     // can be ticked again
    expect(box('me@b.example').checked).toBe(true);
    await userEvent.selectOptions(screen.getByLabelText('Warnings'), 'exported');
    expect(screen.queryByRole('checkbox', { name: 'me@c.example' })).toBeNull();
    expect(screen.getByRole('checkbox', { name: 'me@a.example' })).toBeTruthy();
  });

  it('downloads an earlier file again, and says why one is gone', async () => {
    const s = service(answers({ 'GET /api/runs/run1/exports': { body: { exports: [
      made, { ...made, id: 'e0', created_at: '2026-12-01T10:00:00Z', written: 5, available: false }] } } }));
    files(s, () => new Response(JSON.stringify({ detail: 'An address in this file is now on the do-not-email list, so the file was withdrawn. Preview the mailing list again.' }), { status: 410 }));
    await open();
    expect(await screen.findByText(/No longer available/)).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: /^Download again: mailing-list-authors\.csv of Dec 26, 2026$/ }));
    await screen.findByText(/so the file was withdrawn/);
    expect(saved()).toEqual([]);
  });

  it('saves the website report from the Websites view', async () => {
    const s = service(answers({}));
    files(s, () => csvReply('websites-authors.csv'));
    history.replaceState(null, '', '/#/results/run1');
    render(<App />);
    await userEvent.click(await screen.findByRole('button', { name: 'Export website report' }));
    await waitFor(() => expect(saved()).toEqual(['websites-authors.csv']));
    expect(s.to('GET /api/runs/run1/report.csv').length).toBe(1);
  });
});
