# Demo script (under 3 minutes)

A walkthrough that uses only the built-in synthetic demo: no Xbox, no game and
no network. Everything shown is generated data, and every demo page says so.

**Before you start:** set the checkout up once (see the README), then
double-click **Start F1 Telemetry.command** (or run `.venv/bin/f1-telemetry-app`
and open http://127.0.0.1:8765). A fresh `data/` folder is fine.

## 0:00 – What the app is (20 s)

> "This is a local app for F1 25 Time Trial telemetry. It records the game's UDP
> stream losslessly, then shows where each lap lost time against a reference lap.
> Everything runs on this Mac. I don't have the Xbox here, so I'll use the
> synthetic demo, which goes through exactly the same analysis pipeline."

Show **Record** briefly: *Check connection*, the UDP port, and that nothing is
listening until you ask.

## 0:20 – Open the demo (25 s)

1. Click **Sessions**, then **Open demo**.
2. Point at the yellow banner: **Synthetic demo — not real telemetry**.
3. Click **Open demo**. The panel shows the real stages ("Generating synthetic
   demo data", "Analysing laps", "Finishing") and elapsed time; it finishes in
   about a second.

> "It generated a short Time Trial on a fictional circuit, verified it and
> analysed it. It's stored apart from my recordings and has its own index."

## 0:45 – Laps and the default comparison (25 s)

On the demo page, read the lap table:

- Lap 3 is the fastest valid lap, so it is the default reference.
- Lap 4 is faster on the clock but **"The game marked this lap invalid"**: it
  cut a corner, so it can't be used.
- Lap 6 has **no time**: it was not finished.

> "Excluded laps always say why; the app never quietly drops them."

## 1:10 – Inspect the workspace (45 s)

1. Click **Open demo workspace**.
2. Top: official lap times and sector differences against the reference (+ is
   slower).
3. **Where time was lost**: for each compared lap, the stretches where it fell
   further behind, largest first, by sector and metre range (the fictional
   circuit has no corner names).
4. Click **Show on charts** on the first region. The embedded report zooms its
   synchronized charts and track map to that stretch.
5. Open **Trace evidence** under a region: speed, throttle and brake for both
   laps, measured by the engine.

> "These describe what the telemetry shows, not why, and there's no setup
> advice. The report itself runs sandboxed and can be downloaded as one offline
> HTML file."

## 1:55 – Choose a different reference (35 s)

1. Click **Change laps** (or **Back to demo**).
2. Choose **lap 1** as the reference; tick laps 3 and 5 to compare, untick 2.
3. Click **Analyse these laps**, wait a second, then **Open demo workspace**.

> "Same engine, different question: now lap 3 is shown gaining time against
> lap 1. With real recordings each choice is kept as its own result; the demo
> keeps just one."

## 2:30 – Reset and wrap up (20 s)

1. **Back to demo** → **Reset demo**. Only the demo folder is removed.
2. Back on **Sessions**, your real recordings and results are unchanged.

> "With the Xbox on the same network, it's Record, Stop, Analyse, and the same
> workspace."

**Total: about 2 minutes 50 seconds.**
