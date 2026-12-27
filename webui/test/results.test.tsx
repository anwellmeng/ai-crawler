// @vitest-environment jsdom
// Results, 4.2: two views of one search, jumps and Back, ticks that are remembered, exclusions and blocks,
// retry and refresh with their cost, and the websites that refused our server.
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { PassPreview, Recipient, Results, Website } from '../src/api';
import { App } from '../src/App';
import { passWords, selectedWords, syncTicks, newResultsMemory, whyNone } from '../src/results';
import { job, run, service, type Call } from './fixtures';

const base = {
  'GET /api/me': { body: { name: 'Ann', email: 'ann@people.example' } },
  'GET /api/key': { body: { configured: true, state: 'active', set_at: '2026-12-25T10:00:00Z' } },
  'GET /api/settings': { body: { reuse_days: 180, time_zone: 'UTC' } },
  'GET /api/reviews': { body: { reviews: [] } }, 'GET /api/jobs': { body: { jobs: [] } },
  'GET /api/blocks': { body: { addresses: 0, domains: 0, shown: false, entries: [], history: [] } },
  'GET /api/runs/run1/exports': { body: { exports: [] } },
};
const finished = run({ state: 'finished', job: job({ state: 'done' }) });

const site = (name: string, change: Partial<Website> = {}): Website => ({
  url: `https://${name}.example`, status: 'ok', note: '', checked_on: '2026-12-20', refused: false, retryable: false, failed: false,
  refreshing: false, refresh_error: null, contact_links: [], sources: [{ source_url: '', source_award: '' }],
  addresses: [{ address: `me@${name}.example`, type: 'author', state: 'eligible', page: `https://${name}.example/contact` }],
  ...change,
});
const person = (address: string, sites: string[], change: Partial<Recipient> = {}): Recipient => ({
  address, type: 'author', publisher_possible: false, sites, excluded: false, selected_by_default: true, free_mail: false,
  previously_exported: null, ...change,
});
const results = (change: Partial<Results> = {}): Results => ({
  run: finished, unchecked_domains: 0, counts: { recipients: { eligible: 3 } }, actions: { retry: 0, refresh: 3 },
  websites: [site('a'), site('b'), site('c', { status: 'nothing found', addresses: [], refused: true, retryable: true })],
  recipients: [person('me@a.example', ['https://a.example']), person('me@b.example', ['https://b.example']),
               person('pa@freemail.example', ['https://a.example'], { free_mail: true, type: 'rep' })],
  ...change,
});
const preview = (change: Partial<PassPreview> = {}): PassPreview => ({
  websites: 2, updated: 0, estimate: { per_site: 0.01, low: 0.01, high: 0.03, low_each: 0.005, high_each: 0.015 }, ...change,
});

const answers = (found: Results | ((call: Call, n: number) => Results), more: Record<string, unknown> = {}) => ({
  ...base, 'GET /api/runs': { body: { runs: [finished] } },
  'GET /api/runs/run1/results': (call: Call, n: number) => ({ body: typeof found === 'function' ? found(call, n) : found }),
  ...more,
} as Parameters<typeof service>[0]);

beforeEach(() => {
  sessionStorage.clear();
  window.scrollTo = vi.fn() as typeof window.scrollTo;
  window.scrollBy = vi.fn() as typeof window.scrollBy;
  Element.prototype.scrollIntoView = vi.fn();
  history.replaceState(null, '', '/');
});
afterEach(cleanup);
const open = (hash: string) => { history.replaceState(null, '', `/${hash}`); return render(<App />); };
const view = (name: 'Websites' | 'Mailing list') => userEvent.click(screen.getByRole('button', { name }));
const box = (address: string) => screen.getByRole('checkbox', { name: address }) as HTMLInputElement;
const row = (key: string) => document.querySelector<HTMLElement>(`main [data-key="${key}"]`)!;

describe('the words', () => {
  it('says what a retry or refresh does and costs', () => {
    expect(passWords('retry', preview())).toBe('Retry 2 websites? Likely Claude cost: $0.01 to $0.03.');
    expect(passWords('refresh', preview({ websites: 0 }))).toBe('There is nothing in this search to refresh.');
    expect(passWords('retry', preview({ websites: 0, updated: 1 })))
      .toBe("Show the newer result already found for 1 website? Nothing is visited and Claude isn't asked.");
    expect(passWords('retry', preview({ websites: 1, updated: 2, estimate: { per_site: 0.01, low: 0.02, high: 0.02, low_each: null, high_each: null } })))
      .toBe('Retry 1 website? Likely Claude cost: $0.02. 2 more websites will show a newer result already found, at no cost.');
    expect(passWords('refresh', preview({ estimate: { per_site: null, low: null, high: null, low_each: null, high_each: null } })))
      .toBe("Refresh 2 websites? There isn't enough past usage to estimate the cost.");
  });

  it('says why a website gives nobody to email', () => {
    expect(whyNone(site('a', { addresses: [] }))).toBe('No address was found on this website.');
    const s = site('a', { addresses: [
      { address: 'x@a.example', type: 'author', state: 'listed', page: null },
      { address: 'y@a.example', type: 'author', state: 'dead', page: null },
      { address: 'z@a.example', type: 'check', state: 'unverified', page: null }] });
    expect(whyNone(s)).toBe('No address from this website can be emailed: 1 is on the do-not-email list, '
      + '1 has a mail domain that can’t receive mail, 1 needs checking by hand.');
  });

  it('keeps ticks of addresses still there, defaults new ones, and unticks on exclusion', () => {
    const memory = newResultsMemory();
    syncTicks(memory, [person('a@x.example', []), person('b@x.example', [], { selected_by_default: false })]);
    expect([...memory.ticks]).toEqual([['a@x.example', true], ['b@x.example', false]]);
    memory.ticks.set('a@x.example', false);
    syncTicks(memory, [person('A@x.example', []), person('c@x.example', [])]);
    expect([...memory.ticks]).toEqual([['a@x.example', false], ['c@x.example', true]]);
    syncTicks(memory, [person('a@x.example', []), person('c@x.example', [], { excluded: true, selected_by_default: false })]);
    expect(memory.ticks.get('c@x.example')).toBe(false);
    syncTicks(memory, [person('a@x.example', []), person('c@x.example', [])]);       // included again: its default
    expect(memory.ticks.get('c@x.example')).toBe(true);
    const all = [person('a@x.example', []), person('c@x.example', [])];
    memory.ticks.set('a@x.example', true);
    expect(selectedWords(all, memory.ticks, (r) => r.address.startsWith('a'))).toBe('2 selected, 1 hidden by filters');
  });
});

describe('the two views', () => {
  it('shows websites first, with their notes, the refused filter and no export yet', async () => {
    service(answers(results({ websites: [site('a', { note: 'blocked: https://a.example/contact refused our server.' }), site('c', { refused: true, addresses: [] })] })));
    open('#/results/run1');
    await screen.findByText('https://a.example');
    expect(screen.getByText(/refused our server\./, { selector: 'p' })).toBeTruthy();
    expect(screen.queryByText(/Exporting comes with the next version/)).toBeNull();
    await userEvent.click(screen.getByRole('checkbox', { name: /Refused our server \(1\)/ }));
    expect(screen.queryByText('https://a.example')).toBeNull();
    expect(screen.getByText('https://c.example')).toBeTruthy();
  });

  it('tells a website that failed from one that waits', async () => {
    service(answers(results({ websites: [site('a', { checked_on: null, addresses: [], failed: true, retryable: true }), site('b', { checked_on: null, addresses: [] })] })));
    open('#/results/run1');
    const row = async (name: string) => (await screen.findByRole('heading', { name })).closest('li')!;
    expect(within(await row('https://a.example')).getByText(/^Couldn.t be read$/)).toBeTruthy();
    expect(within(await row('https://b.example')).getByText('Not checked yet')).toBeTruthy();
  });

  it('jumps to the addresses of a website, shows them past the filters, and Back restores where it was', async () => {
    service(answers(results()));
    open('#/results/run1');
    await screen.findByText('https://a.example');
    await view('Mailing list');
    await userEvent.selectOptions(screen.getByLabelText('Type'), 'rep');            // only pa@freemail.example
    expect(screen.queryByRole('checkbox', { name: 'me@a.example' })).toBeNull();
    await view('Websites');
    await userEvent.type(screen.getByRole('searchbox'), 'a.example');
    await userEvent.click(screen.getByRole('button', { name: 'View emails of https://a.example' }));
    expect(screen.getByRole('button', { name: 'Mailing list' }).getAttribute('aria-pressed')).toBe('true');
    expect(row('me@a.example').dataset.hit).toBeDefined();
    expect(row('pa@freemail.example').dataset.hit).toBeDefined();
    expect(screen.queryByRole('checkbox', { name: 'me@b.example' })).toBeNull();
    expect(screen.getByText(/Showing 1 match your filters hide\./)).toBeTruthy();
    expect(box('me@a.example').checked).toBe(true);                                     // no tick changed
    // A second jump points only at its own rows: going back to the list by hand shows no old highlight.
    await userEvent.click(screen.getByRole('button', { name: 'View website of me@a.example' }));
    expect(row('https://a.example').dataset.hit).toBeDefined();
    await view('Mailing list');
    expect(document.querySelector('main [data-hit]')).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: '← Back' }));            // to the addresses of a
    expect(row('me@a.example').dataset.hit).toBeDefined();
    await userEvent.selectOptions(screen.getByLabelText('Type'), '');                  // changed after the jump
    await userEvent.click(screen.getByRole('button', { name: '← Back' }));
    expect(screen.getByRole('button', { name: 'Websites' }).getAttribute('aria-pressed')).toBe('true');
    expect((screen.getByRole('searchbox') as HTMLInputElement).value).toBe('a.example');
    expect(screen.queryByRole('button', { name: '← Back' })).toBeNull();
    await view('Mailing list');
    expect((screen.getByLabelText('Type') as HTMLSelectElement).value).toBe('rep');      // as it was before the jump
  });

  it('says why a website has nobody to email, and jumps back from an address to its websites', async () => {
    service(answers(results()));
    open('#/results/run1');
    await screen.findByText('https://c.example');
    await userEvent.click(screen.getByRole('button', { name: 'View emails of https://c.example' }));
    expect(screen.getByText('No address was found on this website.')).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: 'View website of me@b.example' }));
    expect(row('https://b.example').dataset.hit).toBeDefined();
    expect(row('https://a.example').dataset.hit).toBeUndefined();
    await userEvent.click(screen.getByRole('button', { name: '← Back' }));
    await userEvent.click(screen.getByRole('button', { name: '← Back' }));
    expect(screen.getByRole('button', { name: 'Websites' }).getAttribute('aria-pressed')).toBe('true');
  });
});

describe('ticks and actions on addresses', () => {
  it('remembers ticks across a reload and a visit to another tab, and new addresses take their default', async () => {
    let extra = false;
    service(answers(() => results(extra ? { recipients: [...results().recipients, person('new@b.example', ['https://b.example'], { selected_by_default: false })] } : {})));
    open('#/results/run1');
    await screen.findByText('https://a.example');
    await view('Mailing list');
    expect(screen.getByText('3 selected')).toBeTruthy();
    await userEvent.click(box('me@b.example'));
    expect(screen.getByText('2 selected')).toBeTruthy();
    await userEvent.selectOptions(screen.getByLabelText('Type'), 'rep');
    expect(screen.getByText('2 selected, 1 hidden by filters')).toBeTruthy();
    extra = true;
    await userEvent.click(screen.getByRole('link', { name: 'Settings' }));
    await screen.findByRole('heading', { name: 'Settings' });
    await userEvent.click(screen.getByRole('link', { name: 'Results' }));
    await screen.findByRole('checkbox', { name: 'pa@freemail.example' });
    expect(screen.getByRole('button', { name: 'Mailing list' }).getAttribute('aria-pressed')).toBe('true');
    await userEvent.selectOptions(screen.getByLabelText('Type'), '');
    await waitFor(() => expect(screen.getByRole('checkbox', { name: 'new@b.example' })).toBeTruthy());
    expect([box('me@a.example').checked, box('me@b.example').checked, box('new@b.example').checked]).toEqual([true, false, false]);
  });

  it('excludes the ticked addresses, fetches again, and says how to undo', async () => {
    let excluded = false;
    const s = service(answers(() => results(excluded ? { recipients: [
      person('me@a.example', ['https://a.example'], { excluded: true, selected_by_default: false }),
      person('me@b.example', ['https://b.example']), person('pa@freemail.example', ['https://a.example'], { free_mail: true })] } : {}),
    { 'POST /api/runs/run1/exclusions': () => { excluded = true; return { body: { changed: 2 } }; } }));
    open('#/results/run1');
    await screen.findByText('https://a.example');
    await view('Mailing list');
    await userEvent.click(box('me@b.example'));                                       // untick: not sent
    await userEvent.click(screen.getAllByRole('button', { name: 'Exclude' })[0]);
    await screen.findByText('Excluded 2. Include to undo.');
    expect(s.to('POST /api/runs/run1/exclusions').map((c) => c.body)).toEqual([{ addresses: ['me@a.example', 'pa@freemail.example'], excluded: true }]);
    await waitFor(() => expect(within(row('me@a.example')).getByText('Excluded from this search')).toBeTruthy());
    expect(box('me@a.example').checked).toBe(false);
    expect(s.to('GET /api/runs/run1/results').length).toBe(2);
  });

  it('says to tick something first, sending nothing', async () => {
    const s = service(answers(results({ recipients: [person('me@a.example', ['https://a.example'], { selected_by_default: false })] })));
    open('#/results/run1');
    await screen.findByText('https://a.example');
    await view('Mailing list');
    await userEvent.click(screen.getAllByRole('button', { name: 'Exclude' })[0]);
    expect(screen.getByText('Tick at least one address first.')).toBeTruthy();
    expect(s.to('POST /api/runs/run1/exclusions')).toEqual([]);
  });

  it('asks before blocking a domain, refuses a free mail one at once, and sends the domain', async () => {
    const s = service(answers(results(), { 'POST /api/blocks': { body: { added: ['@a.example'], already: 0, list: {} } } }));
    open('#/results/run1');
    await screen.findByText('https://a.example');
    await view('Mailing list');
    await userEvent.click(screen.getByRole('button', { name: 'Block the entire domain of pa@freemail.example' }));
    expect(screen.getByText('freemail.example is shared by many people. Block single addresses instead.')).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: 'Block the entire domain of me@a.example' }));
    const ask = screen.getByRole('group', { name: /Block everyone at a\.example for all three of you/ });
    expect(s.to('POST /api/blocks')).toEqual([]);
    await userEvent.click(within(ask).getByRole('button', { name: 'Block domain' }));
    await screen.findByText('Blocked everyone at a.example. Undo in Settings.');
    expect(s.to('POST /api/blocks').map((c) => c.body)).toEqual([{ text: '@a.example' }]);
  });

  it('blocks single addresses after asking, and a refusal changes nothing', async () => {
    const s = service(answers(results(), { 'POST /api/blocks': { status: 409, body: { detail: 'Someone else is changing the list. Try again.' } } }));
    open('#/results/run1');
    await screen.findByText('https://a.example');
    await view('Mailing list');
    await userEvent.click(screen.getByRole('button', { name: 'Add me@b.example to the do-not-email list' }));
    const ask = screen.getByRole('group', { name: /Block me@b\.example for all three of you/ });
    await userEvent.click(within(ask).getByRole('button', { name: 'Block' }));
    await screen.findByText('Someone else is changing the list. Try again.');
    expect(s.to('POST /api/blocks').map((c) => c.body)).toEqual([{ text: 'me@b.example' }]);
    expect(box('me@b.example').checked).toBe(true);
  });
});

describe('retry and refresh', () => {
  it('asks with the cost, starts with a key, keeps the key after a lost reply, and goes to the progress', async () => {
    const s = service(answers(results({ actions: { retry: 1, refresh: 3 } }), {
      'POST /api/runs/run1/pass-preview': { body: preview({ websites: 1 }) },
      'POST /api/runs/run1/retry': (_call: Call, n: number) => (n === 1 ? 'lost' : { status: 201, body: job({ id: 'j2' }) }),
      'GET /api/runs/run1': { body: finished },
    }));
    open('#/results/run1');
    await userEvent.click(await screen.findByRole('button', { name: 'Retry failed (1)' }));
    expect(s.to('POST /api/runs/run1/pass-preview').map((c) => c.body)).toEqual([{ action: 'retry', urls: null }]);
    const ask = await screen.findByRole('group', { name: /Retry 1 website\? Likely Claude cost/ });
    expect(s.to('POST /api/runs/run1/retry')).toEqual([]);
    await userEvent.click(within(ask).getByRole('button', { name: 'Start' }));
    await screen.findByRole('alert');
    await userEvent.click(within(screen.getByRole('group', { name: /Retry 1 website/ })).getByRole('button', { name: 'Start' }));
    await waitFor(() => expect(location.hash).toBe('#/run/run1'));
    const keys = s.to('POST /api/runs/run1/retry').map((c) => c.key);
    expect(keys.length).toBe(2);
    expect(keys[0]).toBeTruthy();
    expect(keys[1]).toBe(keys[0]);
    expect(s.to('POST /api/runs/run1/retry')[0].body).toEqual({ urls: null });
  });

  it('refreshes one website from its row, and offers nothing while the search is going', async () => {
    let going = false;
    const s = service(answers(() => results(going ? { run: run(), actions: { retry: 0, refresh: 0 } } : {}), {
      'POST /api/runs/run1/pass-preview': { body: preview({ websites: 1 }) },
      'GET /api/runs': () => ({ body: { runs: [going ? run() : finished] } }),
    }));
    open('#/results/run1');
    await userEvent.click(await screen.findByRole('button', { name: 'Refresh https://b.example' }));
    await screen.findByRole('group', { name: /Refresh 1 website\?/ });
    expect(s.to('POST /api/runs/run1/pass-preview').map((c) => c.body)).toEqual([{ action: 'refresh', urls: ['https://b.example'] }]);
    await userEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(screen.getByRole('button', { name: 'Refresh all… (3)' })).toBeTruthy();
    cleanup();
    going = true;
    service(answers(results({ run: run(), actions: { retry: 2, refresh: 3 } }), { 'GET /api/jobs': { body: { jobs: [job()] } }, 'GET /api/runs': { body: { runs: [run()] } } }));
    open('#/results/run1');
    await screen.findByText('This search is still going. Results fill in as it runs.');
    expect(screen.queryByRole('button', { name: /Retry failed/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /Refresh/ })).toBeNull();
  });

  it('starts a press that only shows newer results, and says nothing is visited', async () => {
    const s = service(answers(results({ actions: { retry: 1, refresh: 3 } }), {
      'POST /api/runs/run1/pass-preview': { body: preview({ websites: 0, updated: 1 }) },
      'POST /api/runs/run1/retry': { status: 201, body: job({ id: 'j2' }) },
      'GET /api/runs/run1': { body: finished },
    }));
    open('#/results/run1');
    await userEvent.click(await screen.findByRole('button', { name: 'Retry failed (1)' }));
    const ask = await screen.findByRole('group', { name: /Nothing is visited and Claude isn't asked/ });
    await userEvent.click(within(ask).getByRole('button', { name: 'Start' }));
    await waitFor(() => expect(s.to('POST /api/runs/run1/retry').length).toBe(1));
  });

  it('says so when there is nothing to do, and shows a refusal', async () => {
    service(answers(results({ actions: { retry: 1, refresh: 3 } }), {
      'POST /api/runs/run1/pass-preview': { body: preview({ websites: 0 }) },
    }));
    open('#/results/run1');
    await userEvent.click(await screen.findByRole('button', { name: 'Retry failed (1)' }));
    await screen.findByText('There is nothing in this search to retry.');
    expect(screen.queryByRole('button', { name: 'Start' })).toBeNull();
  });
});

describe('websites that refused our server', () => {
  it('counts them and saves their file', async () => {
    const created = vi.fn(() => 'blob:x');
    URL.createObjectURL = created as typeof URL.createObjectURL;
    URL.revokeObjectURL = vi.fn();
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    const s = service(answers(results()));
    const plain = globalThis.fetch;
    globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith('/refused.csv')) {
        s.calls.push({ method: 'GET', path: String(input), body: undefined, key: null });
        return new Response('author_website_url,source_url,source_award\r\n', {
          headers: { 'Content-Disposition': 'attachment; filename="refused-authors.csv"' } });
      }
      return plain(input, init);
    }) as typeof fetch;
    open('#/results/run1');
    await screen.findByText(/1 website refused our server\./);
    await userEvent.click(screen.getByRole('button', { name: 'Save these websites' }));
    await waitFor(() => expect(click).toHaveBeenCalled());
    const link = click.mock.contexts[0] as HTMLAnchorElement;
    expect(link.download).toBe('refused-authors.csv');
    expect(created).toHaveBeenCalled();
    click.mockRestore();
  });
});

it('shows recipients and notes from strangers as text', async () => {
  const bad = '<img src=x onerror=alert(1)>';
  service(answers(results({ websites: [site('a', { note: bad })], recipients: [person(`${bad}@x.example`, [`https://${bad}`])] })));
  open('#/results/run1');
  await screen.findByText(`Note: ${bad}`);
  await act(() => view('Mailing list'));
  expect(screen.getByRole('checkbox', { name: `${bad}@x.example` })).toBeTruthy();
  expect(document.querySelector('main img')).toBeNull();
});
