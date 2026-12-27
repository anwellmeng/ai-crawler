// A button that is switched off while its request runs, or that goes with what it
// did, drops the focus to the top of the page, and someone using the keyboard or a
// screen reader has to start again. This keeps their place, for every view at once.
// Explicit focus calls win: nothing here takes the focus from something that has it.

/** Where the place can be kept when the element itself has gone. */
const PLACES = 'li, ul, ol, section, form, fieldset, [role=group], [role=list], [role=region]';
const FOCUSABLE = 'a[href], button, input, select, textarea, summary, [tabindex]';

let placing = false;
/** True while the focus is being put back, so that nothing scrolls because of it. */
export const isPlacing = () => placing;

export function lostFocus(): boolean {
  const active = document.activeElement;
  return !active || active === document.body;
}

/** Focus without scrolling, also something that can't normally have the focus. */
export function place(target: HTMLElement | null | undefined, ring?: boolean): void {
  if (!target) return;
  if (!target.matches(FOCUSABLE)) {
    target.setAttribute('tabindex', '-1');
    // Only for as long as it has the focus, so that a click inside it does nothing new.
    const leave = () => {
      if (document.activeElement === target) return;      // only the window lost the focus
      target.removeAttribute('tabindex');
      target.removeEventListener('blur', leave);
    };
    target.addEventListener('blur', leave);
  }
  placing = true;
  try {
    // focusVisible isn't in TypeScript's types yet; browsers without it decide by themselves.
    target.focus({ preventScroll: true, ...(ring === undefined ? {} : { focusVisible: ring }) } as FocusOptions);
  } finally {
    placing = false;
  }
}

/** Watch `root` and keep the person's place. Returns how to stop. */
export function keepFocus(root: HTMLElement): () => void {
  let last: HTMLElement | null = null;
  let around: HTMLElement[] = [];
  let keyboard = false;
  let timer: ReturnType<typeof setTimeout> | undefined;

  // The person moved, so there is no place to go back to until they focus something.
  const forget = () => { last = null; around = []; };
  const remember = (event: FocusEvent) => {
    const target = event.target;
    if (!(target instanceof HTMLElement) || target === document.body) return;
    last = target;
    around = [];
    for (let up = target.parentElement; up && up !== document.body; up = up.parentElement) around.push(up);
  };
  const check = () => {
    timer = undefined;
    if (!last || !document.hasFocus()) return;
    const active = document.activeElement;
    if (!lostFocus() && active !== last) return;
    if (last.isConnected) {
      // Switched off: wait until it is on again.
      if (active !== last && !last.matches(':disabled')) place(last, keyboard);
      return;
    }
    const next = around.find((e) => e.isConnected && e.matches(PLACES) && !e.matches(':disabled') && !e.closest('[hidden]'))
      ?? root.querySelector<HTMLElement>('main h1') ?? root.querySelector<HTMLElement>('h1');
    forget();
    place(next, keyboard);
  };
  // After React's effects, so that a view's own focus call comes first.
  const later = () => { timer ??= setTimeout(check, 0); };

  const pointer = () => { keyboard = false; forget(); };
  const key = (event: KeyboardEvent) => {
    keyboard = true;
    // Where Tab goes is the new place; out of the document, there is none.
    if (event.key === 'Tab') forget();
  };

  const observer = new MutationObserver(later);
  observer.observe(root, { childList: true, subtree: true, attributes: true, attributeFilter: ['disabled'] });
  document.addEventListener('focusin', remember);
  document.addEventListener('pointerdown', pointer, true);
  document.addEventListener('keydown', key, true);
  window.addEventListener('focus', later);
  return () => {
    observer.disconnect();
    clearTimeout(timer);
    document.removeEventListener('focusin', remember);
    document.removeEventListener('pointerdown', pointer, true);
    document.removeEventListener('keydown', key, true);
    window.removeEventListener('focus', later);
  };
}
