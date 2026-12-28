// @vitest-environment jsdom
// The focus is kept when what had it is switched off or taken away.
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { keepFocus } from '../src/focus';

let stop: () => void;
const el = <T extends HTMLElement = HTMLButtonElement>(id: string) => document.getElementById(id) as T;
const settle = () => new Promise((done) => setTimeout(done, 5));
/** jsdom leaves the focus on a switched-off button; browsers don't. */
function drop(): void {
  const active = document.activeElement as HTMLButtonElement;
  const off = active.disabled;
  active.disabled = false;
  active.blur();
  active.disabled = off;
}

beforeEach(() => {
  document.body.innerHTML = `<div id="root"><main><h1 id="top" tabindex="-1">Title</h1>
    <ul id="list"><li id="row"><button id="one">One</button></li><li><button id="two">Two</button></li></ul>
    <fieldset id="set"><button id="three">Three</button></fieldset>
    <div><button id="loose">Loose</button></div></main></div>`;
  // jsdom says the document has lost the focus after a blur(), which `drop` needs.
  vi.spyOn(document, 'hasFocus').mockReturnValue(true);
  stop = keepFocus(el<HTMLDivElement>('root'));
});
afterEach(() => { stop(); vi.restoreAllMocks(); document.body.innerHTML = ''; });

it('gives the focus back once a switched-off button is on again', async () => {
  el('one').focus();
  el('one').disabled = true;
  drop();
  await settle();
  expect(document.activeElement).toBe(document.body);
  el('one').disabled = false;
  await settle();
  expect(document.activeElement).toBe(el('one'));
});

it('counts a switched-off fieldset around it too', async () => {
  el('three').focus();
  el<HTMLFieldSetElement>('set').disabled = true;
  el<HTMLFieldSetElement>('set').disabled = false;
  el('three').blur();
  el<HTMLFieldSetElement>('set').disabled = true;
  await settle();
  expect(document.activeElement).not.toBe(el('three'));
  el<HTMLFieldSetElement>('set').disabled = false;
  await settle();
  expect(document.activeElement).toBe(el('three'));
});

it('goes to the nearest place still there when the button is taken away', async () => {
  el('one').focus();
  el('one').remove();
  await settle();
  const row = el<HTMLLIElement>('row');
  expect(document.activeElement).toBe(row);
  expect(row.getAttribute('tabindex')).toBe('-1');
  row.remove();
  await settle();
  expect(document.activeElement).toBe(el('list'));
  el('two').focus();
  expect(el('list').hasAttribute('tabindex')).toBe(false);
});

it('goes to the heading when there is no such place', async () => {
  el('loose').focus();
  el('loose').remove();
  await settle();
  expect(document.activeElement).toBe(el('top'));
});

it('forgets once the person presses somewhere or tabs away', async () => {
  for (const move of [() => new Event('pointerdown', { bubbles: true }), () => new KeyboardEvent('keydown', { key: 'Tab', bubbles: true })]) {
    el('two').focus();
    el('two').dispatchEvent(move());
    el('two').blur();
    el('loose').toggleAttribute('disabled');
    await settle();
    expect(document.activeElement).toBe(document.body);
  }
});

it('waits while the document itself has no focus', async () => {
  el('one').focus();
  vi.mocked(document.hasFocus).mockReturnValue(false);
  el('one').remove();
  await settle();
  expect(document.activeElement).toBe(document.body);
  vi.mocked(document.hasFocus).mockReturnValue(true);
  window.dispatchEvent(new Event('focus'));
  await settle();
  expect(document.activeElement).toBe(el('row'));
});

it('takes nothing from what has the focus by then', async () => {
  el('one').focus();
  el('one').disabled = true;
  drop();
  el('two').focus();
  el('one').disabled = false;
  await settle();
  expect(document.activeElement).toBe(el('two'));
  el('two').remove();
  el('loose').focus();
  await settle();
  expect(document.activeElement).toBe(el('loose'));
});
