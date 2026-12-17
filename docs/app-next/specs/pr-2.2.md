# PR 2.2 spec (draft): Results as two linked views, Websites and Mailing List

Source: `docs/HANDOFF-app-next.md` Phase 2 §1, and `docs/app-next/plan.md` row 2.2. Built on PR 2.1's
`Api.review(run_id)` and `save_results(…, selection)`. Where this file and the plan differ, this
file wins.

## Goal
Results shows a run two ways, linked to each other:
- **Websites:** one row per site. It shows everything found there, including forms, review-only
  addresses, every source, failure reasons and a per-site Refresh.
- **Mailing List:** one row per address that can be emailed, with a tick box and the warnings
  that apply to it.

From either view you can jump to the related rows in the other and come back with **Back**.
Ticking and unticking chooses what Save writes. Navigating never changes what is ticked.

No new rules for who can be emailed: everything comes from `review()` (PR 2.1). The page only
filters, sorts and selects what it is given.

## 1. Layout
- Results keeps the run picker and **Rename…**. **Show** (the status filter) moves into the
  Websites view.
- Under it, a two-button switch: **Websites (N)** and **Mailing List (M selected of E)**. The
  chosen one is marked with `aria-pressed`.
- Each view has its own toolbar:
  - a search field, which filters as you type;
  - filters;
  - **Select all shown** and **Clear shown** (Mailing List only);
  - a line "`S` selected of `E`, `H` hidden by filters".
- **Save…** stays in the top bar. In 2.2 it saves the current selection
  (`save_results(run_id, null, selection)`). PR 2.3 replaces it with an export that shows a
  preview first.
  - The message after saving gives `written`.
  - If `dropped` has any count, it adds "`n` left out at the last check: on your do-not-email
    list / their mail domain can't take mail".
  - With `history_pending` it adds "The export will be recorded when the app next starts."
  - Then it reloads `review()`, so the "Exported before" labels show at once.

## 2. Websites view
A table with one row per `review().websites` entry, in list order by default:

| Column | Content |
|---|---|
| Website | url (text, not a link) |
| Status | effective status, the same words as today |
| Addresses | each address with its column (author, agent/publicist, check), and a badge for its state: **Can email**, **On your do-not-email list** (screen only), **Mail domain problem: reason**, **Check by hand**, **Also on another site** (with `also_on`). Shows where it was found (`page`) when known. |
| Contact pages | links, as text |
| Found via | **every** source: award and source page |
| Checked | date, plus the failed-refresh warning (as now) |
| | **View emails**, **Refresh** |

- **Filters:** status (the existing Show list) and a search over the url, the addresses and the
  sources.
- **Sort:** by Website, Status or Checked; click a header, and click again to reverse.

## 3. Mailing List view
A table with one row per `review().recipients` entry:

| Column | Content |
|---|---|
| ☐ | tick box; its label is the address |
| Address | text |
| Type | Author / Agent or publicist |
| Warnings | **Possible publisher** (still selected by default), **Exported before: DATE (run NAME)** or **Exported before (old record, DATE)**, **Excluded from this run** (PR 2.3 sets these; shown already) |
| Websites | how many, plus **View website** |

- **Filters:**
  - type (all, authors, agents/publicists);
  - warnings (any, possible publisher, exported before, excluded);
  - selection (all, selected, not selected);
  - a search over the address and its websites.
- **Sort:** by Address, Type or Websites.
- **The starting selection** is each recipient's `selected_by_default`.
  - The page keeps the selection per run, in memory, for as long as the app is open.
  - After a reload (for example after a Refresh pass), addresses that are still there keep their
    tick, and new ones start at their default.
- **Select all shown** and **Clear shown** change only the rows the filters show.
- The count line always gives the total selected across every filter.

## 4. Linked navigation
- **View website** on a recipient:
  1. switches to Websites;
  2. highlights **every** site the address is on (`sites`);
  3. scrolls to the first one.
- **View emails** on a site:
  1. switches to Mailing List;
  2. highlights the recipients whose `sites` include it.
  3. If none can be emailed, a line under the toolbar says why, from that site's address states.
     For example: "No address from this website can be emailed: 1 is on your do-not-email list,
     1 needs checking by hand." Or: "No address was found on this website."
- **Hidden matches:** if the current filters or search hide a match, they are suspended until
  Back and a line says "Showing N matches your filters hide." Only the matches are added back:
  every other row keeps its filter.
- **Back** appears after a jump. It restores the previous view, its filters, search, sort and
  scroll position, and clears the highlight. Jumps can chain (recipient → site → recipient), and
  Back undoes them one at a time.
- No jump ever ticks or unticks anything.

## 5. Rules
- Every text from the run (urls, addresses, notes, sources, reasons) goes in with `textContent`.
  No `innerHTML` with data, and links stay plain text. The CSP is unchanged.
- Listed addresses appear only on screen, marked. They are never in a file (PR 2.1 enforces that).
- The page never decides who can be emailed. A recipient missing from `review()` can't be
  selected, and the selection it sends is cut to the eligible addresses on the server anyway.
- About 2,000 sites must stay usable. Build the rows once per reload, filter by setting `hidden`
  and sort by reordering. Don't rebuild everything on each keystroke.
- Keyboard: the tick boxes are real checkboxes; the switch and the view buttons are real buttons.

## 6. Tests
**UI harness** (real `Api`, a temp database with pinned results, made-up addresses):
- one address on two sites:
  - **View website** highlights both sites;
  - **View emails** on either site highlights that one recipient.
- two addresses on one site: **View emails** highlights both, and **View website** from each
  comes back to that site.
- a site whose only address is listed: **View emails** explains why, and it has no recipient row.
- filters and Back:
  1. filter to authors and untick one;
  2. jump to a site that the status filter hides: it is shown with the "your filters hide" line;
  3. Back: the authors filter, the untick and the scroll position are as before.
- **Select all shown** under a filter changes only the shown rows. The total line counts every
  selected row.
- the starting selection leaves out the previously exported and keeps possible publishers ticked
  and flagged.
- Save sends exactly the ticked addresses: the file has those rows, and the history has those
  addresses.
- HTML in a note, a source or an address-like string is shown as text.

**Python:** none beyond PR 2.1's, unless `review()` needs a field for these views. Add it there,
with a test.
