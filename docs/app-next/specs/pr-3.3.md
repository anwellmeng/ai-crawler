# PR 3.3 spec: add a new award from the window (guided discovery)

Source: `docs/HANDOFF-app-next.md` Phase 3 §2, and `docs/app-next/plan.md` row 3.3. Built on 3.1
(award files, the library) and 3.2 (the job slot, collecting). Where this file and the plan
differ, this file wins.

## Goal
- **Add a new award** in Run:
  1. The user gives a display name and the URL of a winners, finalists or books page.
  2. The app runs the existing discovery (`scrapers/discover.py`) in the background, with progress
     in plain language.
  3. It shows what it found: a sample of listing or book pages, each with the author website it
     would take.
  4. The user **Approves**, and the award is saved locally, ready to collect (3.2).
- **The user labels where the page structure can't decide.** Claude labels first only if the user
  allows it and a key is set. Claude never writes a rule, and neither does the user: discovery
  derives the rule from the labels and verifies it, as it does today.
- **Discovery's Claude cost is shown on its own**, apart from analysis cost, before (as a possible
  cost) and after (as the actual cost).

Out of scope: correcting a proposed sample row after the fact (3.4); combined awards (3.5); sharing
by file (3.6).

## 1. A discovery job (`discovering.py`)
- **`Discoverer`**, like 3.2's `Collector`: one background thread with its own event loop; `start`,
  `stop`, `snapshot`, `join`.
  - It shares the one-job-at-a-time rule with runs and collections.
  - It refuses until the app's browser is ready: discovery may need it, and `make_fetchers` decides.
- `start(url, name, use_claude)`:
  - `url` must be http(s).
  - `name` is the display name: 1–80 characters, trimmed.
  - The award id comes from `discover.derive_name(url)`, made unique against the library by adding
    `_2`, `_3`… It is never `library`.
- It runs `discover.discover(url, fetchers, name=id, progress=..., ask=asker)` with the default
  budget, and records each progress line (the newest 50) for `snapshot()`.
- **Stop** cancels the task and closes the fetchers. Nothing is saved.

## 2. Who labels: `WindowAsker`
- It implements `discover.Asker`, so discovery's two questions can be answered in the window:
  - `author_links(unsettled)`: the "extract" question;
  - `listing_link(unsettled)`: the "structure" question.
- **How it works:**
  - It publishes the question in `snapshot()["question"]`, built from `Unsettled`'s candidates
    (see below), then awaits an `asyncio.Future`.
  - `Api.answer_discovery(question_id, answer)` resolves the Future through
    `loop.call_soon_threadsafe`. A stale `question_id` is refused.
  - **Stop** while waiting cancels the Future.
- **What the question shows:**
  - **extract:** per page, its title and URL, then its candidate links (URL, link text, label, a
    short context). The answer per page is a candidate index, or −1 for **None of these**.
  - **structure:** the candidate groups (template, size, example links, reason). The answer is one
    index, or **None of these**.
- **With `use_claude` and a key set:** a `ChainAsker` asks Claude (`discover_llm.LLMAsker`) first.
  - If Claude's answer is usable (no `error`, `picks` not None, or `url` not None), the window still
    shows it as a **proposal**, with Claude's reason. The user confirms it or changes it, and
    discovery gets the user's final answer.
  - If Claude has no usable answer, the user is asked plainly.
  - An `AskAborted` from Claude (bad key, no credit, spend limit) is shown once ("Claude can't be
    asked: …"). The user is then asked instead.
- **Without `use_claude`, or with no key:** the user is asked directly.
- Discovery's own rules don't change: at most one question of each kind, and labels must yield a
  rule that selects exactly the labelled links and nothing where the user said none. Otherwise it
  stays `Unsettled` and no recipe is written.

## 3. Cost
- `LLMAsker` records the usage of each reply (`input_tokens`, `output_tokens`), whether the answer
  was used or not.
- `config.DISCOVER_LLM_PRICE_INPUT` and `DISCOVER_LLM_PRICE_OUTPUT` hold the US-dollar prices per
  million tokens for `DISCOVER_LLM_MODEL`.
  - Leave the values as clearly named placeholders with a `TODO(orchestrator)` comment. The
    orchestrator checks the current prices and fills them in at review.
  - A test asserts they are positive numbers.
- **Before starting:** the page says, when Claude is allowed, "Claude may be asked up to 2 questions
  while working this out; each costs about `$x`." `$x` is from a fixed estimate of 20,000 input and
  4,000 output tokens per question, and is labelled an estimate.
- **After:** the actual discovery cost (sum of usage × price) is shown, and stored with the award as
  local metadata (§5), never in the award file.

## 4. The result
- `snapshot()` at the end gives:
  - `findings`: step, choice, evidence, confidence, in plain words. A small dictionary maps step
    names such as `structure`, `pagination`, `extract`, `chrome` to sentences. Unknown steps show
    as-is.
  - `sample`: up to 20 rows of (listing or book page, author website); the counts of failed,
    no-match and ambiguous pages; and skipped publisher links with their reasons.
  - `unsettled`: each with its question in plain words.
  - `recipe_ready`: true when discovery produced a recipe *and* its sample has at least one row,
    which is discovery's own rule for writing a recipe.
  - `cost`.
- **Approve** (`Api.save_discovered(token)`) is offered only when `recipe_ready`.
  - It builds an `Award` (id, display name, the recipe's site, the recipe without `discovery`) and
    saves it with `save_award` into `awards.local_dir()` as `<id>.award.json`, origin "yours".
  - Editions follow 3.1's rules: a template gives editions; urls give one `all`; an input recipe
    can't come out of discovery.
  - It refuses if a file with that id appeared meanwhile.
- **Discard** saves nothing.
- With no recipe, the page explains why, from `unsettled`, and offers **Try again** (with Claude
  allowed, when it wasn't and a key is set) or **Cancel**.
  - It never falls back to a guessed link.

## 5. Local award metadata
- New table `award_meta` (`award_id TEXT PRIMARY KEY, created_at, discovered_from TEXT,
  discovery_cost REAL, discovery_tokens_in INTEGER, discovery_tokens_out INTEGER`), schema v5,
  additive.
- `list_awards` adds `discovered_from` and `discovery_cost` for awards that have them.
- Award files stay free of local data (3.6 shares them).

## 6. Window
- Run tab, Award Library card: **Add a new award…** opens a panel with:
  - name, URL, and a check box "Let Claude help where the page structure is unclear (costs a
    little; see below)", disabled with a note when no key is set;
  - the cost line;
  - **Start** / **Cancel**.
- **Discovery card** (where the run and the collection show):
  - the progress lines and **Stop**;
  - when a question is waiting, the question card (§2) with **Use these answers** (and, for Claude's
    proposal, "Claude suggested …: reason");
  - at the end, the findings, the sample table (both columns plain text, not links), the problems,
    the cost, then **Approve and save** / **Discard** (or **Try again** / **Cancel**).
- After a save, the library reloads and shows the new award as "yours", with **Collect…**.
- Every text from a site, a candidate link or Claude goes on the page with `textContent` only.

## 7. Tests
- **Job**, with `FakeFetcher` and `tests/sites.py` fake award sites; the discover tests show how to
  build one that discovery settles alone and one that it leaves `Unsettled` at extract:
  - a settled site gives `recipe_ready`, and Approve writes a valid `.award.json` that `library()`
    lists as "yours";
  - an id clash gets `_2`;
  - `library` is never used as an id;
  - Stop saves nothing;
  - one job at a time.
- **WindowAsker:**
  - an unsettled extract publishes a question; answering with the right indices yields a recipe;
  - **None of these** everywhere yields no recipe and an explanation;
  - a stale `question_id` is refused;
  - Stop while waiting ends the job.
- **ChainAsker** (fake Anthropic client, `tests/fakes.py`):
  - Claude's usable answer is shown as a proposal and the user's change wins;
  - Claude's unusable answer falls through to the user;
  - `AskAborted` is shown once and then the user is asked;
  - usage is recorded and priced.
- **No key, or Claude not allowed:** no Claude request is made (the fake client counts calls).
- **Schema v5** migration; `award_meta` written on save; `list_awards` shows the cost.
- **UI harness:**
  - the Add panel with and without a key;
  - progress;
  - a question answered in the page;
  - the sample shown as text (a candidate link text holding HTML);
  - Approve adds the award to the library.
- Every fix lands with a test that fails without it.
