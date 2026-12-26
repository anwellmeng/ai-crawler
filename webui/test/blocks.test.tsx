// @vitest-environment jsdom
// The shared do-not-email list in Settings: what it says, what it sends, and that its ticks are its own.
import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Award, BlockEntry, BlockList, BlocksPreview } from '../src/api';
import { App } from '../src/App';
import {
  addedWords, blockQuestion, blockedBy, countWords, domainsIn, hidden, mask, previewWords, removedWords, removeQuestion,
  selectedWords, selection,
} from '../src/blocks';
import { service } from './fixtures';

const base = {
  'GET /api/me': { body: { name: 'Ann', email: 'ann@people.example' } },
  'GET /api/key': { body: { configured: true, state: 'active', set_at: '2026-12-25T10:00:00Z' } },
  'GET /api/settings': { body: { reuse_days: 180, time_zone: 'UTC' } },
  'GET /api/reviews': { body: { reviews: [] } }, 'GET /api/runs': { body: { runs: [] } }, 'GET /api/jobs': { body: { jobs: [] } },
};
const AT = '2027-01-03T10:00:00+00:00';
const entry = (text: string, change: Partial<BlockEntry> = {}): BlockEntry =>
  ({ entry: text, domain: text.startsWith('@'), by: 'Ben', you: false, at: AT, ...change });
const list = (texts: string[], change: Partial<BlockList> = {}): BlockList => {
  const entries = texts.map((t) => entry(t));
  const domains = entries.filter((e) => e.domain).length;
  return { addresses: entries.length - domains, domains, shown: true, entries, history: [], ...change };
};
const preview = (change: Partial<BlocksPreview> = {}): BlocksPreview => ({
  file_name: 'opt outs.csv', addresses: 120, domains: 2, already: 4, shared: ['gmail.com'],
  examples: ['a@site.example', 'b@site.example'], stamp: 'st1', ...change });
const award = (id: string, name: string): Award => ({
  id, name, site: `https://${id}.test`, origin: 'added', version: 1, built_in_changed: false, verified: null, input: false,
  needs_start_pages: false, editions: [{ key: 'a', label: 'A', complete: null, attempt: null }], saved: null,
});

/** The service's own masking: the page must never be sent a whole address before "Show entries". */
const masked = (texts: string[]) => hidden(list(texts));

beforeEach(() => {
  sessionStorage.clear();
  window.scrollTo = vi.fn() as typeof window.scrollTo;
  window.scrollBy = vi.fn() as typeof window.scrollBy;
  Element.prototype.scrollIntoView = vi.fn();
  history.replaceState(null, '', '/');
});
afterEach(cleanup);
const open = (hash: string) => { history.replaceState(null, '', `/${hash}`); return render(<App />); };
const section = () => screen.findByRole('region', { name: 'Do-not-email list' });

describe('the words', () => {
  it('masks an address and leaves a whole domain', () => {
    expect([mask('jane@site.example'), mask('@site.example')]).toEqual(['j•••@site.example', '@site.example']);
    const out = JSON.stringify(hidden({ ...list(['jane@site.example']), history: [{ change: 'added', count: 1, entries: ['jane@site.example'], by: null, you: true, at: AT }] }));
    expect(out).not.toContain('jane@');
  });
  it('counts in the right units', () => {
    expect(countWords(list([]))).toBe('Nobody is on the list yet.');
    expect(countWords({ ...list([]), addresses: 214, domains: 3 })).toBe('214 addresses and 3 whole domains.');
    expect(countWords({ ...list([]), addresses: 1, domains: 0 })).toBe('1 address.');
    expect([addedWords(2, 1), addedWords(1, 0), addedWords(0, 3)]).toEqual(['Added 2. 1 was already on the list.', 'Added 1.', 'Added 0. 3 were already on the list.']);
  });
  it('finds the domains it must ask about, and only those', () => {
    expect(domainsIn('jane@site.example, @Site.example\n@other.example @site.example')).toEqual(['site.example', 'other.example']);
    expect(domainsIn('jane@site.example')).toEqual([]);
    expect(blockQuestion(['example.com'])).toBe('Block everyone at example.com, for all three of you?');
    expect(blockQuestion(['a.example', 'b.example', 'c.example'])).toBe('Block everyone at these 3 domains: a.example, b.example, c.example, for all three of you?');
  });
  it('says what removing does', () => {
    expect(removeQuestion(3)).toBe('Take 3 entries off the list, for all three of you? They can be emailed again from anyone’s search. An address left out of a search stays left out.');
    const now = list(['@site.example']);
    expect(blockedBy('jane@site.example', now)).toBe('@site.example');
    expect(blockedBy('@news.site.example', now)).toBe('@site.example');
    expect(removedWords(3, ['jane@site.example'], now)).toEqual(['Removed 3.', 'jane@site.example is still blocked by @site.example.']);
  });
  it('counts what is ticked where the search hides it', () => {
    const all = list(['ann@a.example', 'bob@b.example', 'cat@a.example']);
    const shown = selection(all, 'a.example', new Set(['ann@a.example', 'bob@b.example', 'gone@x.example']));
    expect([shown.matching.length, shown.selected, shown.hiddenSelected]).toEqual([2, ['ann@a.example', 'bob@b.example'], 1]);
    expect([selectedWords(3, 1), selectedWords(2, 0)]).toEqual(['3 selected, 1 hidden by the search', '2 selected']);
  });
  it('words a preview', () => {
    expect(previewWords(preview())).toBe('opt outs.csv: 120 new addresses, 2 new domains, 4 already on the list.');
    expect(previewWords(preview({ addresses: 0, domains: 0 }))).toBe('opt outs.csv: nothing new to add, 4 already on the list.');
  });
});

describe('the section', () => {
  it('shows nothing whole until asked, and forgets it again', async () => {
    const texts = ['jane@site.example', 'bob@site.example', '@other.example'];
    const s = service({ ...base, 'GET /api/blocks': (call) => ({ body: call.path.includes('show=1') ? list(texts) : masked(texts) }) });
    open('#/settings');
    const box = await section();
    await within(box).findByText('2 addresses and 1 whole domain.');
    expect(box.textContent).not.toContain('jane@');
    expect(box.textContent).toContain('j•••@site.example');
    const toggle = within(box).getByRole('button', { name: 'Show entries' });
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    await userEvent.click(toggle);
    await within(box).findByText('jane@site.example');
    expect(s.calls.filter((c) => c.path === '/api/blocks?show=1')).toHaveLength(1);
    expect(within(box).getAllByText(/Added by Ben/)).toHaveLength(3);
    await userEvent.click(within(box).getByLabelText('jane@site.example', { exact: false }));
    await userEvent.click(within(box).getByRole('button', { name: 'Hide entries' }));
    expect(box.textContent).not.toContain('jane@');
    await userEvent.click(within(box).getByRole('button', { name: 'Show entries' }));
    await within(box).findByText('jane@site.example');
    expect(within(box).getByRole('button', { name: /Remove selected \(0\)/ })).toBeTruthy();      // the ticks went too
  });

  it('asks before blocking a whole domain, and drops the remembered results', async () => {
    let now = list([]);
    const s = service({ ...base, 'GET /api/blocks': () => ({ body: hidden(now) }), 'POST /api/blocks': (call) => {
      now = list(['jane@site.example', '@other.example']);
      return { body: { added: ['@other.example', 'jane@site.example'], already: 1, list: now, sent: call.body } };
    } });
    const app = open('#/settings');
    const box = await section();
    await within(box).findByText('Nobody is on the list yet.');
    await userEvent.type(within(box).getByLabelText(/Email addresses or @domains/), 'jane@site.example @other.example');
    const add = within(box).getByRole('button', { name: 'Add to list' });
    await userEvent.click(add);
    const question = within(box).getByRole('group', { name: 'Block everyone at other.example, for all three of you?' });
    expect(s.to('POST /api/blocks')).toHaveLength(0);
    await userEvent.click(within(question).getByRole('button', { name: 'Cancel' }));
    expect(document.activeElement).toBe(add);
    await userEvent.click(add);
    await userEvent.dblClick(within(box).getByRole('button', { name: 'Yes, block' }));
    await within(box).findByText('Added 2. 1 was already on the list.');
    expect(s.to('POST /api/blocks')).toHaveLength(1);
    expect(s.to('POST /api/blocks')[0].body).toEqual({ text: 'jane@site.example @other.example' });
    expect((within(box).getByLabelText(/Email addresses or @domains/) as HTMLTextAreaElement).value).toBe('');
    expect(box.textContent).not.toContain('jane@');      // the reply holds the whole list; the entries are closed
    app.unmount();
  });

  it('adds once for a double press', async () => {
    const s = service({ ...base, 'GET /api/blocks': { body: masked([]) }, 'POST /api/blocks': 'never' });
    open('#/settings');
    const box = await section();
    await userEvent.type(within(box).getByLabelText(/Email addresses or @domains/), 'jane@site.example');
    await userEvent.dblClick(within(box).getByRole('button', { name: 'Add to list' }));
    within(box).getByRole('button', { name: 'Adding…' }).click();
    expect(s.to('POST /api/blocks')).toHaveLength(1);
  });

  it('keeps the text after an error, and says it as the service does', async () => {
    service({ ...base, 'GET /api/blocks': { body: masked([]) },
      'POST /api/blocks': { status: 422, body: { detail: 'gmail.com is shared by many people. Block single addresses instead.' } } });
    open('#/settings');
    const box = await section();
    const text = within(box).getByLabelText(/Email addresses or @domains/);
    await userEvent.type(text, '@gmail.com');
    await userEvent.click(within(box).getByRole('button', { name: 'Add to list' }));
    await userEvent.click(within(box).getByRole('button', { name: 'Yes, block' }));
    expect((await within(box).findByRole('alert')).textContent).toBe('gmail.com is shared by many people. Block single addresses instead.');
    expect((text as HTMLTextAreaElement).value).toBe('@gmail.com');
  });

  it('removes what is ticked, also where the search hides it', async () => {
    const texts = ['ann@a.example', 'bob@b.example', 'cat@a.example', '@b.example'];
    const s = service({ ...base, 'GET /api/blocks': (call) => ({ body: call.path.includes('show=1') ? list(texts) : masked(texts) }),
      'POST /api/blocks/remove': { body: { removed: ['ann@a.example', 'bob@b.example'], covered: ['bob@b.example'], list: list(['cat@a.example', '@b.example']) } } });
    open('#/settings');
    const box = await section();
    await userEvent.click(await within(box).findByRole('button', { name: 'Show entries' }));
    await userEvent.click(await within(box).findByLabelText(/bob@b\.example/));
    await userEvent.type(within(box).getByLabelText('Search the list'), 'a.example');
    await userEvent.click(within(box).getByLabelText(/ann@a\.example/));
    expect(within(box).getByText('2 selected, 1 hidden by the search')).toBeTruthy();
    const button = within(box).getByRole('button', { name: 'Remove selected (2)…' });
    await userEvent.click(button);
    const question = within(box).getByRole('group', { name: /Take 2 entries off the list, for all three of you\?/ });
    await userEvent.click(within(question).getByRole('button', { name: 'Remove' }));
    await within(box).findByText('Removed 2.');
    expect(within(box).getByText('bob@b.example is still blocked by @b.example.')).toBeTruthy();
    expect((s.to('POST /api/blocks/remove')[0].body as { entries: string[] }).entries.sort()).toEqual(['ann@a.example', 'bob@b.example']);
  });

  it('shows a file before adding it, and a newer preview if the list changed', async () => {
    let imports = 0;
    const s = service({ ...base, 'GET /api/blocks': { body: masked([]) }, 'POST /api/blocks/import': (call) => {
      imports += 1;
      if (!call.path.includes('stamp=')) return { body: preview() };
      if (call.path.includes('stamp=st1')) {
        return { status: 409, body: { detail: 'The list has changed since you looked. Nothing was added. Check the file again.', preview: preview({ addresses: 119, stamp: 'st2' }) } };
      }
      return { body: { added: 121, list: list(['a@site.example']) } };
    } });
    open('#/settings');
    const box = await section();
    const file = new File(['a@site.example\n'], 'opt outs.csv', { type: 'text/csv' });
    await userEvent.upload(box.querySelector('input[type=file]') as HTMLInputElement, file);
    await within(box).findByText('opt outs.csv: 120 new addresses, 2 new domains, 4 already on the list.');
    expect(within(box).getByText('Left out, because many people share them: gmail.com.')).toBeTruthy();
    await userEvent.click(within(box).getByRole('button', { name: 'Add 122 entries' }));
    expect((await within(box).findByRole('alert')).textContent).toMatch(/The list has changed since you looked/);
    await userEvent.click(within(box).getByRole('button', { name: 'Add 121 entries' }));
    await within(box).findByText('Added 121.');
    expect(imports).toBe(3);
    expect(s.calls.map((c) => c.path).filter((p) => p.startsWith('/api/blocks/import'))).toEqual(
      ['/api/blocks/import', '/api/blocks/import?stamp=st1', '/api/blocks/import?stamp=st2']);
  });

  it('says it is not known whether a lost import was added, and looks again', async () => {
    let n = 0;
    service({ ...base, 'GET /api/blocks': { body: masked([]) }, 'POST /api/blocks/import': (call) => {
      n += 1;
      return call.path.includes('stamp=') ? 'lost' : { body: preview({ addresses: n === 1 ? 120 : 0, domains: n === 1 ? 2 : 0, already: n === 1 ? 4 : 126 }) };
    } });
    open('#/settings');
    const box = await section();
    await userEvent.upload(box.querySelector('input[type=file]') as HTMLInputElement, new File(['x'], 'opt outs.csv'));
    await userEvent.click(await within(box).findByRole('button', { name: 'Add 122 entries' }));
    expect((await within(box).findByRole('alert')).textContent).toMatch(/isn’t known whether they were added/);
    await within(box).findByText('opt outs.csv: nothing new to add, 126 already on the list.');
    expect(within(box).getByRole('button', { name: 'Close' })).toBeTruthy();
  });
});

describe('two kinds of ticks', () => {
  // The desktop's bug: one selection shared between two lists. Here an award and an entry have the same name.
  it('never touches the award library’s, nor the other way round', async () => {
    const name = 'jane@site.example';
    let now = [name, 'bob@site.example'];
    const s = service({ ...base,
      'GET /api/awards': { body: { awards: [award('jane', name), award('other', 'Other award')], removed: [], problems: [] } },
      'GET /api/blocks': (call) => ({ body: call.path.includes('show=1') ? list(now) : masked(now) }),
      'POST /api/blocks/remove': () => { now = ['bob@site.example']; return { body: { removed: [name], covered: [], list: list(now) } }; } });
    open('#/awards');
    const library = await screen.findByRole('checkbox', { name: new RegExp(name) });
    await userEvent.click(library);
    expect((library as HTMLInputElement).checked).toBe(true);

    await userEvent.click(screen.getByRole('link', { name: 'Settings' }));
    const box = await section();
    await userEvent.click(await within(box).findByRole('button', { name: 'Show entries' }));
    const listed = await within(box).findByRole('checkbox', { name: new RegExp(name) });
    expect((listed as HTMLInputElement).checked).toBe(false);
    expect(within(box).getByRole('button', { name: 'Remove selected (0)…' })).toBeTruthy();
    await userEvent.click(within(box).getByRole('checkbox', { name: /bob@site\.example/ }));
    await userEvent.click(within(box).getByRole('checkbox', { name: /Select all/ }));      // ticks both entries
    await userEvent.click(within(box).getByRole('checkbox', { name: /bob@site\.example/ }));
    await userEvent.click(within(box).getByRole('button', { name: 'Remove selected (1)…' }));
    await userEvent.click(within(box).getByRole('button', { name: 'Remove' }));
    await within(box).findByText('Removed 1.');
    expect(s.to('POST /api/blocks/remove')[0].body).toEqual({ entries: [name] });

    await userEvent.click(screen.getByRole('link', { name: 'Award library' }));
    const again = await screen.findByRole('checkbox', { name: new RegExp(name) });
    expect((again as HTMLInputElement).checked).toBe(true);
    expect((screen.getByRole('checkbox', { name: /Other award/ }) as HTMLInputElement).checked).toBe(false);
    await userEvent.click(again);      // unticking the award touches nothing in the list
    await userEvent.click(screen.getByRole('link', { name: 'Settings' }));
    await waitFor(async () => expect((await section()).textContent).toContain('1 address.'));
  });
});
