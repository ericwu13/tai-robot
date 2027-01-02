# Dashboard 迴圈 Loops tab — design and plan

Approved by the owner on 2026-12-31: visualization only. Broken loops are
marked, not fixed.

## Why

Reviewing the whole system means knowing which outputs (trades, news
scores, scorecards, verdicts) come back as inputs, and which are written
and never used again. Nothing shows that today; 工作流程 only shows W1–W5.

## Goals / non-goals

- One tab with a map of every feedback loop, each step's status, the code
  that writes and reads it, and when its data last changed.
- Broken loops first.
- No change to trading, evolution, scoring or any data file. Read-only.
- Not a complete data-flow diagram: only the loops and what feeds them.

## Approaches

1. **Curated map in the repo, checked by tests (picked).** Accurate, and a
   rename or deletion of the code it cites fails a test.
2. Generate the graph from the source. Rejected: most file paths come from
   settings at run time, so a scan misses real edges and invents others.
3. A drawing in the docs. Rejected: no live switch state or data age, and
   nothing notices when it goes stale.

## Design

- `scripts/dashboard/loops.py` holds nodes, edges and loops. A loop is a
  ring of node ids; its steps are the edges between consecutive nodes.
- Edge state: `ok`, `partial`, `human`, `missing`, or a `portfolio.yaml`
  switch, read from the install so the page shows the real setting.
- Loop status is computed from its edges, worst first: `broken` (missing),
  `off` (switch off or unreadable), `partial` (human or partial), `closed`.
- `GET /api/loops` returns labels in the page language, statuses, code
  references and data ages. File paths of the host never reach a client.
- Records kept only to be looked at (decision log, AI usage, …) are listed
  apart as 刻意不閉環, so they do not read as faults.
- `CRITICAL` names the outputs that, when wrong, late or ignored, send a
  wrong order, miss a protective one, or let losses run unchecked. Each names
  the one loop that corrects it and takes that loop's status.
- Page: critical outputs (worst first), SVG map, selection bar, detail of the
  selected loop, loop list. `#loops=<id>` opens a loop.
- A click picks a loop when only one owns the step, or when the box is a
  critical output (its own loop). A shared step lists its loops instead.
  Arrow keys, Enter and Esc do the same.
- One dot travels the selected loop, waits at steps done by hand, and stops at
  the first break. It can be paused, a refresh does not restart it, and
  reduced motion shows only the numbered steps.

## Tasks

1. `tests/test_dashboard_loops.py` then `loops.py`: every ring has its
   edges; every code reference resolves to a real symbol; the status rules;
   the switches (on, off, unreadable); data ages; no paths in the payload;
   code marked "never called" still has no caller.
2. `/api/loops` in `server.py`, tested over HTTP in both languages.
3. The tab in `static/index.html`, zh and en, light and dark, narrow
   screen; checked in a browser.
4. One line in `CLAUDE.md`: a PR that closes, opens or moves a loop
   updates `loops.py`.

## Review focus

- No `portfolio.yaml` on this machine: switches read as off with "設定讀不到".
- A malformed `portfolio.yaml`: same, and the endpoint still answers 200.
- An empty or missing `data/live`: the map renders, ages show "—".
- No `news` settings: news nodes have no age, nothing fails.
- Switching language or leaving the tab while a request is in flight.
