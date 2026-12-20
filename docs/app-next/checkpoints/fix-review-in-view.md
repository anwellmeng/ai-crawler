# Fix: review and progress cards out of view

- Bug: "Review websites" / "Review again" / "Review selected…" filled `#review` (top card) while the button is far down; Start's `scrollTo(0,0)` left `#current` below the Award Library card.
- Fix: `#current` moved right after the "New run" card (`ui/index.html`); `showReview()` in `ui/app.js` scrolls the New run card to the top (instant) and focuses `#review-summary` (tabindex -1). Called after previewCollection from Review websites, Review again, Export website URLs, and after reviewSelected; not from previewFile or the re-preview when a run ends. Stale "next update" paragraph removed.
- Tests: `Harness.in_view`/`small_window` (1000x700); assertions in test_collect_ui (Review websites, Review again), test_multi_ui (Review selected), test_window_ui (progress after Start). test_awards_ui no longer expects the stale text. Each new assertion fails with the src changes stashed.
- Suite: python3 -m pytest tests/ -q → 1204 passed (1203 before + 1 new test).
- Follow-up: scrollIntoView behavior "auto" (older WebKit safe); export-URLs test now asserts #review and #export-urls-message in view (fails with showReview a no-op).
