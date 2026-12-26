// The shared do-not-email list, as the Settings page holds it. No React here.
// Memory only: gone at sign-out.
import type { BlockList, BlocksPreview } from './api';
import { cutList } from './sharing';
import { number, plural } from './words';

/** upload.MAX_UPLOAD and the longest text the service takes. */
export const MAX_LIST_BYTES = 5 * 1024 * 1024;
export const MAX_TEXT = 20_000;
export const MAX_REMOVE = 5_000;
export const PAGE = 200;
const HINTS = 5;
const COVERED_SHOWN = 5;

export interface Note { good: boolean; lines: string[] }

export interface BlocksMemory {
  /** Typed and not yet added; stays when the page is left. */
  text: string;
  addNote?: Note;
  removeNote?: Note;
  /** The question being asked. */
  asking: '' | 'add' | 'remove';
  /** The one request that changes or opens the list. */
  busy: '' | 'show' | 'add' | 'remove' | 'import';
  /** What is drawn. Holds whole addresses only while the entries are open. */
  list?: BlockList;
  loadError: string;
  open: boolean;
  query: string;
  ticks: Set<string>;
  shown: number;
  changesOpen: boolean;
  /** Goes up with each request for the list and each reply that replaces it: older replies are dropped. */
  round: number;
  /** Goes up when the entries are hidden, so that a late reply doesn't open them again. */
  visit: number;
  /** A file being imported; stays when the page is left. */
  file?: File;
  preview?: BlocksPreview;
  reading: string;
  importError: string;
  importAlert: string;
  importNote: string;
  focus: '' | 'preview' | 'file';
}

export const newBlocksMemory = (): BlocksMemory => ({
  text: '', asking: '', busy: '', loadError: '', open: false, query: '', ticks: new Set(), shown: PAGE,
  changesOpen: false, round: 0, visit: 0, reading: '', importError: '', importAlert: '', importNote: '', focus: '',
});

/** `jane@site.example` -> `j•••@site.example`; a whole domain stays. As the service does it. */
export function mask(entry: string): string {
  const at = entry.lastIndexOf('@');
  return at > 0 ? `${Array.from(entry)[0]}•••${entry.slice(at)}` : entry;
}

export const hidden = (list: BlockList): BlockList => (list.shown ? {
  ...list,
  shown: false,
  entries: list.entries.map((e) => ({ ...e, entry: mask(e.entry) })),
  history: list.history.map((h) => ({ ...h, entries: h.entries.map(mask) })),
} : list);

/** Take a list just sent. Without the entries open, nothing whole is kept. */
export function take(memory: BlocksMemory, list: BlockList): void {
  memory.round += 1;
  memory.loadError = '';
  memory.list = memory.open ? list : hidden(list);
  if (memory.open) {
    const here = new Set(list.entries.map((e) => e.entry));
    memory.ticks = new Set([...memory.ticks].filter((entry) => here.has(entry)));
  }
}

/** "Hide entries", and leaving the page: forget the whole addresses and the ticks. */
export function hide(memory: BlocksMemory): void {
  memory.visit += 1;
  memory.round += 1;
  memory.open = false;
  memory.query = '';
  memory.ticks = new Set();
  memory.shown = PAGE;
  memory.asking = '';
  memory.removeNote = undefined;
  if (memory.busy === 'show') memory.busy = '';
  if (memory.list) memory.list = hidden(memory.list);
}

const domainWords = (n: number) => plural(n, 'whole domain');
const entries = (n: number) => plural(n, 'entry', 'entries');

export function countWords(list: BlockList): string {
  const parts = [
    list.addresses ? plural(list.addresses, 'address', 'addresses') : '',
    list.domains ? domainWords(list.domains) : '',
  ].filter(Boolean);
  return parts.length ? `${parts.join(' and ')}.` : 'Nobody is on the list yet.';
}

export const hints = (list: BlockList) => list.entries.slice(0, HINTS).map((e) => mask(e.entry));

/** The `@domain` entries in what was typed, without the "@". */
export function domainsIn(text: string): string[] {
  const found = text.split(/[\s,]+/).filter((t) => /^@(?:[\p{L}\p{N}_-]+\.)+[\p{L}\p{N}_-]+$/u.test(t));
  return [...new Set(found.map((t) => t.slice(1).toLowerCase()))];
}

export const blockQuestion = (domains: string[]) => (domains.length === 1
  ? `Block everyone at ${domains[0]}, for all three of you?`
  : `Block everyone at these ${number(domains.length)} domains: ${cutList(domains)}, for all three of you?`);

export const removeQuestion = (n: number) =>
  `Take ${entries(n)} off the list, for all three of you? ${n === 1 ? 'It' : 'They'} can be emailed again from `
  + 'anyone’s search. An address left out of a search stays left out.';

export const addedWords = (added: number, already: number) =>
  `Added ${number(added)}.${already ? ` ${number(already)} ${already === 1 ? 'was' : 'were'} already on the list.` : ''}`;

/** The `@domain` entry that still blocks a removed address or subdomain. */
export function blockedBy(entry: string, list: BlockList): string | null {
  const domains = new Set(list.entries.filter((e) => e.domain).map((e) => e.entry));
  const labels = entry.slice(entry.lastIndexOf('@') + 1).split('.');
  for (let i = 0; i < labels.length - 1; i += 1) {
    const above = `@${labels.slice(i).join('.')}`;
    if (above !== entry && domains.has(above)) return above;
  }
  return null;
}

export function removedWords(removed: number, covered: string[], list: BlockList): string[] {
  const lines = covered.slice(0, COVERED_SHOWN).map((entry) =>
    `${entry} is still blocked by ${blockedBy(entry, list) ?? 'another entry'}.`);
  const more = covered.length - lines.length;
  return [`Removed ${number(removed)}.`, ...lines, ...(more > 0 ? [`${number(more)} more are still blocked too.`] : [])];
}

/** What the search shows, and what is ticked, also where the search hides it. */
export function selection(list: BlockList, query: string, ticks: Set<string>) {
  const sought = query.trim().toLowerCase();
  const matching = sought ? list.entries.filter((e) => e.entry.toLowerCase().includes(sought)) : list.entries;
  const selected = list.entries.filter((e) => ticks.has(e.entry)).map((e) => e.entry);
  const inView = new Set(matching.map((e) => e.entry));
  return { matching, selected, hiddenSelected: selected.filter((entry) => !inView.has(entry)).length };
}

export const selectedWords = (selected: number, out: number) =>
  `${number(selected)} selected${out ? `, ${number(out)} hidden by the search` : ''}`;

export function previewWords(preview: BlocksPreview): string {
  const { file_name: name, addresses, domains, already } = preview;
  const listed = already ? `${number(already)} already on the list` : '';
  if (!addresses && !domains) return `${name}: nothing new to add${listed ? `, ${listed}` : ''}.`;
  const parts = [
    addresses ? plural(addresses, 'new address', 'new addresses') : '',
    domains ? plural(domains, 'new domain') : '',
    listed,
  ].filter(Boolean);
  return `${name}: ${parts.join(', ')}.`;
}

export const addLabel = (preview: BlocksPreview) => `Add ${entries(preview.addresses + preview.domains)}`;
