// Importing an award file, and the words about an award's past. No React here.
// Memory only: gone at sign-out.
import type { AwardVersion, By, Differences, ImportPreview } from './api';
import { plural } from './words';

/** awards.MAX_FILE_BYTES in the service. */
export const MAX_AWARD_BYTES = 2_000_000;
const SHOWN_LABELS = 10;

export interface ImportMemory {
  /** Sent again to save: the service keeps nothing between the two steps. */
  file?: File;
  preview?: ImportPreview;
  /** The name of the file being checked. */
  reading: string;
  saving: string;
  error: string;
  /** Said above the preview: why it is shown again. */
  alert: string;
}

export const newImportMemory = (): ImportMemory => ({ reading: '', saving: '', error: '', alert: '' });

export const who = (by: Pick<By, 'by' | 'you'>) => (by.you ? 'you' : by.by || 'somebody');

export const editionsLine = (count: number, first: string[]) => {
  if (!count) return 'No editions yet';
  const more = count > first.length ? ` and ${count - first.length} more` : '';
  return `${plural(count, 'edition')}: ${first.join(', ')}${more}`;
};

export const cutList = (labels: string[]) => (labels.length > SHOWN_LABELS
  ? `${labels.slice(0, SHOWN_LABELS).join(', ')} and ${labels.length - SHOWN_LABELS} more` : labels.join(', '));

export function differenceLines(found: Differences, fileName: string, libraryName?: string): string[] {
  return [
    found.only_in_file.length ? `Only in the file: ${cutList(found.only_in_file)}` : '',
    found.only_here.length ? `Only in the library: ${cutList(found.only_here)}` : '',
    found.recipe_same ? 'Reads the site the same way.' : 'Reads the site in a different way.',
    found.name_same ? '' : libraryName
      ? `Different name: “${fileName}” in the file, “${libraryName}” in the library.`
      : `Different name: the file calls it “${fileName}”.`,
    found.start_pages_kept ? 'The library’s winners pages are kept; the file’s new ones are added.' : '',
  ].filter(Boolean);
}

const CHANGE_WORDS: Record<AwardVersion['change'], string> = {
  'start pages': 'Winners pages added', added: 'Added', imported: 'Imported', edited: 'Changed',
  restored: 'Restored', removed: 'Removed',
};

export const changeWords = (version: AwardVersion, builtIn: boolean) =>
  (builtIn && version.removed && version.change === 'restored'
    ? 'Went back to the built-in version' : CHANGE_WORDS[version.change] ?? 'Changed');
