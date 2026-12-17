# PR 1.1 implementer checkpoint

## Status (milestone 1: Python)
- Found uncommitted Python work already in the tree (window_api.py explain/_problem/get_status/get_state/list_runs; diagnostics.py). Reviewed, kept; added missing DETAILS_LENGTH import.
- Deviation: setup problem is stored as `_setup["problem"]` (dict, redacted details) rather than `_setup["detail"]`.

## Next
- JS/HTML/CSS, tests/ui harness, unit tests, full suite.

## Milestone 2: JS done
- app.js: call() bridge error, watch() helper (bounded back-off), poll/watchSetup use it, renderProblem + PROBLEM_ACTIONS, retrySetup, retryBridge; index.html: #setup-problem, #bridge-lost/#bridge-retry, #current-problem; style.css: .details.
- Next: tests/ui harness + unit tests.
- Milestone 3: unit tests done (test_diagnostics, test_window_api updated). Next: tests/ui.

## Milestone 4: done
- tests/ui/{__init__,harness,test_window_ui}.py: 4 scenarios, run (not skipped) in ~18 s. Full suite: 719 passed.
- Deviation: lost-bridge test takes ~9 s because of real back-off (0.7+1+2+3 s); no test hook in production JS.
- Nothing committed.

## Review fixes
- BACKOFF now [700,1000,2000,3000], banner when failures > BACKOFF.length (still 5th failure); comments fixed.
- Harness.running() removes self.tmp (shutil.rmtree) after _shutdown.
