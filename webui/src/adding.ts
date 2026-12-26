// Adding an award: what a person has typed, answered and corrected and not yet
// sent, and the rules for it. No React here. Memory only: gone at sign-out.
import { newKey, type AnswerBody, type Discovery, type DiscoveryResult, type Labels, type Question } from './api';
import { plural } from './words';
import { shortSite } from './awards';

/** The answers to one question: page (or '' for the only one) to the link's place, -1 for none. */
export interface Answers { picks: Map<string, number>; attempted: boolean }

/** A listing's correction is the set of links that are not authors'; a single page's is its author's link, or null. */
export type Correction = string | null | Set<string>;
export interface Corrections {
  revision: number;
  values: Map<string, Correction>;
  /** The service accepted a check of these and its result hasn't come yet. */
  sent: boolean;
  note: string;
}

export interface AddingMemory {
  draft: { name: string; url: string };
  formError: string;
  /** By discovery and question, so an answer is never applied to another question. */
  answers: Map<string, Answers>;
  corrections: Map<string, Corrections>;
  /** Pages whose choices are open, by discovery and page. */
  open: Set<string>;
  /** Said about an award, as it was at this revision. */
  notes: Map<string, { revision: number; text: string }>;
  /** What a job this page started is doing. */
  doing: Map<string, 'answer' | 'check'>;
  keys: Map<string, { body: string; key: string }>;
}

export const newAddingMemory = (): AddingMemory => ({
  draft: { name: '', url: '' }, formError: '', answers: new Map(), corrections: new Map(), open: new Set(),
  notes: new Map(), doing: new Map(), keys: new Map(),
});

/** The same request after a lost reply carries the same key; a different one gets a new key. */
export function keyFor(memory: AddingMemory, slot: string, request: unknown): string {
  const body = JSON.stringify(request);
  let kept = memory.keys.get(slot);
  if (!kept || kept.body !== body) {
    kept = { body, key: newKey() };
    memory.keys.set(slot, kept);
  }
  return kept.key;
}

export const sameSite = <T extends { site: string }>(awards: T[], url: string): T | undefined => {
  const typed = shortSite(url.trim()).toLowerCase();
  return typed.includes('.') ? awards.find((a) => shortSite(a.site).toLowerCase() === typed) : undefined;
};

export function answersFor(memory: AddingMemory, discovery: string, question: string): Answers {
  const slot = `${discovery}:${question}`;
  let answers = memory.answers.get(slot);
  if (!answers) {
    answers = { picks: new Map(), attempted: false };
    memory.answers.set(slot, answers);
  }
  return answers;
}

export const groupsOf = (question: Question): string[] =>
  (question.kind === 'extract' ? question.pages.map((p) => p.page) : ['']);

/** The groups without an answer. The first link (0) and "None of these" (-1) are answers. */
export const unanswered = (question: Question, answers: Answers): string[] =>
  groupsOf(question).filter((group) => answers.picks.get(group) === undefined);

export const stillNeeded = (count: number) =>
  `${plural(count, 'question')} still ${count === 1 ? 'needs' : 'need'} an answer`;

/** null while an answer is missing: then nothing is sent. */
export function answerBody(question: Question, answers: Answers): AnswerBody | null {
  if (unanswered(question, answers).length) return null;
  if (question.kind === 'structure') {
    return { question_id: question.id, picks: null, index: answers.picks.get('') as number };
  }
  return { question_id: question.id, index: null,
           picks: Object.fromEntries(question.pages.map((p) => [p.page, answers.picks.get(p.page) as number])) };
}

/** Whether a correction still says something about this result: its page and links
 * are still offered, and it differs from what is taken. */
function fits(result: DiscoveryResult, page: string, value: Correction): boolean {
  const entry = result.pages.find((p) => p.page === page);
  if (!entry) return false;
  const offered = (url: string) => entry.links.some((l) => l.url === url);
  if (value instanceof Set) return result.per_page === 'many' && value.size > 0 && [...value].every(offered);
  return result.per_page === 'one' && value !== entry.current && (value === null || offered(value));
}

export function correctionsFor(memory: AddingMemory, id: string, revision: number): Corrections {
  let found = memory.corrections.get(id);
  if (!found) {
    found = { revision, values: new Map(), sent: false, note: '' };
    memory.corrections.set(id, found);
  }
  return found;
}

/** Bring what was corrected up to the result now shown. Safe to call on every draw. */
export function reconcile(memory: AddingMemory, view: Discovery): Corrections {
  const kept = correctionsFor(memory, view.id, view.revision);
  if (view.state !== 'result' || !view.result) return kept;
  if (kept.revision === view.revision) {
    // A check that didn't finish, or found no rule: they are still unchecked.
    kept.sent = false;
    return kept;
  }
  const checked = kept.sent && !view.check;
  const before = kept.values.size;
  if (checked) kept.values.clear();
  for (const [page, value] of kept.values) {
    if (!fits(view.result, page, value)) kept.values.delete(page);
  }
  kept.note = !checked && !view.check && before
    ? `This result changed after you made your corrections.${kept.values.size < before
      ? ` ${plural(before - kept.values.size, 'correction')} no longer applied and ${before - kept.values.size === 1 ? 'was' : 'were'} removed.` : ''} Look at the pages again.`
    : '';
  kept.revision = view.revision;
  kept.sent = false;
  return kept;
}

/** Only what the person changed: the service already holds everything else. */
export function labelsOf(result: DiscoveryResult, corrections: Corrections): Labels {
  return Object.fromEntries(result.pages.flatMap((entry): [string, Labels[string]][] => {
    const value = corrections.values.get(entry.page);
    if (value === undefined) return [];
    if (value instanceof Set) {
      return [[entry.page, Object.fromEntries(entry.links.map((l) => [l.url, !value.has(l.url)]))]];
    }
    return [[entry.page, value]];
  }));
}

/** Why the award can't be saved yet, or ''. */
export function whyNotSave(result: DiscoveryResult, corrections: Corrections): string {
  if (corrections.values.size) return 'Check your corrections first, or undo them.';
  if (!result.ready) {
    return result.reason || (result.sample.total
      ? 'This sample can’t be saved as it is. Correct it, or discard it.'
      : 'The sample found no author websites, so there is nothing to save.');
  }
  return '';
}

export const nothingFound = (result: DiscoveryResult) => result.per_page === null;
