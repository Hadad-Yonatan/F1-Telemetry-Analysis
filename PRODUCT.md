# Product

<!-- impeccable:product-schema 1 -->

Source: the user's approved product direction (2026-12-02) and the governing local
plan, plus repository evidence. No interview was re-run; facts below are those the
user already confirmed. Visual direction is deliberately **not** decided here.

## Platform

web

## Users

One person: the project owner, a sim-racing driver who plays F1 25 Time Trial on an
Xbox and analyses their own laps on a Mac on the same home network. They are
technically capable and set the project up once from a terminal, but every ordinary
action afterwards (check connection, record, stop, browse, analyse, inspect, settings)
must work from the browser. Typical scene: sitting at the desk beside the screen
between driving runs, controller nearby, checking whether the last stint was recorded
and where time was lost.

## Product Purpose

A polished personal-project local web app that receives F1 25 UDP telemetry from the
Xbox, records it losslessly, and makes the existing deep deterministic lap analysis
(lap/sector deltas, loss regions, corners, motion and track map, consistency)
usable without a terminal. Success: the owner can go connect → record → stop →
browse → analyse → choose reference → inspect synchronized evidence entirely in the
browser, and can explain what the evidence does and does not show.

## Positioning

Deterministic, versioned, offline analysis computed from the untouched original
packets. The browser only displays backend-computed results; nothing is estimated,
smoothed into advice, or sent anywhere. Unknown stays unknown.

## Operating Context

- Runs only on the owner's Mac, loopback HTTP, launched locally (double-click launcher
  is a later task). No accounts, cloud, hosting, installer or PyPI.
- Xbox sends UDP (default port 20777) over the LAN; one recording or connection check
  at a time. Recording continues when the browser refreshes, navigates or closes.
- Existing standalone HTML reports open inside a sandboxed, unique-origin frame.
- Primary focus is **Time Trial**. Practice/qualifying/race decoding and Setup
  experiments exist but stay outside primary navigation.

## Capabilities and Constraints

- Stack is fixed: Python, Flask, Jinja templates, plain JavaScript. Reuse the existing
  engine, reports, maps and library; no framework or backend rewrite.
- Offline runtime: no external fonts, scripts or requests. Bundled Atkinson
  Hyperlegible (OFL) already ships with the report.
- Security contracts must survive every UI change: app CSP, same-Origin + per-instance
  CSRF token on every mutation, strict loopback Host, unique-origin report sandbox,
  one owner process and one operation lease.
- Contracts frozen: core schema 1, algorithm 1.1.0, F1CAP v1, normalized CSV v1 and
  all analysis math.
- Status is truthful: stages, packet/byte counts and elapsed time; never invented
  percentages. Stale input (>3 s silence) is shown but does not end recording.
- Implemented today: connection check, start/stop recording with live status, indexed
  session list with filters, session/lap/comparison/region/corner/setup detail pages,
  sandboxed standalone report, Setup experiments (experimental).
- Not yet implemented (later tasks, must not be faked): recording browser and
  organisation (Task 4), in-browser analysis jobs (Task 5), lap/reference choice
  (Task 6), synchronized telemetry workspace (Task 7), evidence overview (Task 8),
  settings/help/maintenance (Task 9), launcher (Task 10), offline demo (Task 13).
- Terminology: "connection check", "recording", "capture" (raw .f1cap file),
  "session" (analysed bundle), "lap", "reference lap", "comparison lap",
  "loss region", "corner", "motion".

## Evidence on Hand

- Real private captures and analysed bundles exist on the owner's machine under
  `data/`; they are personal and are never committed or shown in public material.
- Automated proof uses production loopback UDP sockets and synthetic fixtures.
  **No real Xbox browser recording has been validated yet**; nothing may claim it.
- Track calibration exists only for some layouts; unsupported layouts are metre-only
  and must not gain invented corner names.

## Product Principles

1. Truth over polish: every number shown is computed by the backend and labelled with
   its unit and availability; missing evidence is shown as missing.
2. Never lose a recording: recording state is visible everywhere and no navigation,
   refresh or tab close can stop it.
3. Simple surface, deep engine: the first screen of each area is minimal; depth is
   revealed progressively, not hidden or dumbed down.
4. Local and private: nothing leaves the Mac; no terminal for ordinary use.
5. Time Trial first: experimental modes never compete with the primary journey.

## Accessibility & Inclusion

Keyboard-operable throughout with visible focus; respects reduced motion; light and
dark colour schemes; text and state never rely on colour alone (channel identity also
carries a label/shape); desktop and narrow (390 px) layouts without horizontal page
overflow.

## Decided Visual Direction

Coordinator-approved on 2026-12-02 under the authority the owner delegated for
in-task design choices (not a personal selection of colours or fonts by the
owner): the "pit board" direction recorded in `DESIGN.md`; dark primary scheme
that follows the OS light setting; collapsed session filters in the full app;
bundled Barlow Condensed and Atkinson Hyperlegible; same-origin scripts on
full-app pages so recording status is live on every screen.

## Open Decisions

- A user-facing theme setting (not provided; the OS scheme is followed).
- Session list refinement (names, search, archive) and editable settings are
  later tasks, not visual decisions.
