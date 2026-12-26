import { useEffect, useRef, type ReactNode } from 'react';
import { useMemoryChanges, useSession } from './context';
import type { ApiError } from './api';

export function Heading({ children, note }: { children: ReactNode; note?: ReactNode }) {
  const session = useSession();
  const ref = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (!session.focusHeading) return;
    session.focusHeading = false;
    ref.current?.focus({ preventScroll: true });
  }, [session]);
  return (
    <div className="intro">
      <h1 ref={ref} tabIndex={-1}>{children}</h1>
      {note && <p>{note}</p>}
    </div>
  );
}

export function BackToLibrary() {
  return <p><a className="button" href="#/awards" aria-label="Back to the Award library">← Award library</a></p>;
}

export function Tag({ kind = '', children }: { kind?: '' | 'good' | 'caution' | 'bad'; children: ReactNode }) {
  return <span className={`tag ${kind}`}>{children}</span>;
}

export function Bar({ value, label }: { value: 'busy' | { done: number; total: number }; label: string }) {
  if (value === 'busy') {
    return <span className="track" role="progressbar" aria-label={label}><i className="move" /></span>;
  }
  return (
    <span className="track" role="progressbar" aria-label={label} aria-valuemin={0} aria-valuemax={value.total} aria-valuenow={value.done}>
      <i style={{ width: `${(100 * value.done) / Math.max(1, value.total)}%` }} />
    </span>
  );
}

export function Problem({ error, retry }: { error: ApiError | string | undefined; retry?: () => void }) {
  if (!error) return null;
  return (
    <div className="note bad" role="alert">
      <span>{typeof error === 'string' ? error : error.message}</span>
      {retry && <button type="button" onClick={retry}>Try again</button>}
    </div>
  );
}

/** Asks in the page: browser dialogs are easy to dismiss by accident. */
export function Confirm({ question, yes, no = 'Cancel', onYes, onNo }: {
  question: string; yes: string; no?: string; onYes: () => void; onNo: () => void;
}) {
  const ref = useRef<HTMLButtonElement>(null);
  useEffect(() => { ref.current?.focus(); }, []);
  return (
    <div className="note caution confirm" role="group" aria-label={question}>
      <p>{question}</p>
      <div className="row">
        <button ref={ref} type="button" onClick={onNo}>{no}</button>
        <button type="button" className="primary" onClick={onYes}>{yes}</button>
      </div>
    </div>
  );
}

/** A group that opens and closes, and stays as the person left it. */
export function Group({ id, initial, summary, children }: {
  id: string; initial: boolean; summary: ReactNode; children: ReactNode;
}) {
  const session = useSession();
  useMemoryChanges();
  const open = session.awards.groups.get(id) ?? initial;
  return (
    <details className="box group" open={open} onToggle={(event) => {
      const next = event.currentTarget.open;
      if (next === open) return;
      session.awards.groups.set(id, next);
      session.changed();
    }}>
      <summary>{summary}</summary>
      {children}
    </details>
  );
}
