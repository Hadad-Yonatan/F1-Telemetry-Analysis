# Double-click launcher (developer checkout)

Two files in the repository root start and stop the local app from Finder:

- **Start F1 Telemetry.command** starts the app for this checkout and opens
  http://127.0.0.1:8765 in the default browser. If the app is already running for
  this checkout's `data` folder, it only opens the browser at that app.
- **Stop F1 Telemetry.command** quits the running app for this checkout's `data`
  folder.

This is not an installer and nothing is installed, upgraded or released by
either file. They expect a checkout that has been set up once:

```sh
cd /path/to/F1-Telemetry-Analysis
python3 -m venv .venv            # Python 3.11 or newer
.venv/bin/python -m pip install -e '.[library]'
```

## What Start does

1. Uses the checkout's own `.venv/bin/python` and `src` folder. Without `.venv`
   it prints the three setup commands above and stops (exit 3). If Flask or
   f1-packets cannot be imported by that Python it prints the exact
   `pip install -e '.[library]'` command and stops (exit 3). It never installs
   anything itself.
2. Looks in `data/app/server.json` for a running app for this data folder and
   confirms it by asking that port for the app's identity
   (`GET /api/app/v1/instance`), which must return the same per-run instance
   identifier. If it matches, the existing app is reused: no second app starts,
   and the browser opens at its address, whatever `--port` says.
3. Otherwise it checks the HTTP port (default 8765):
   - free: it starts the app (below);
   - another copy of this app (another data folder, another checkout, or an older
     version without the identity endpoint): it is not reused; the message names
     its address and how to use another port (exit 2);
   - any other program: it is not reused and nothing is opened; the message
     suggests quitting that program, `--port`, and how to see what is listening
     (exit 2).
4. Starts `python -m f1_telemetry.local_app --data-dir <checkout>/data --port N`
   in its own session, so closing the Terminal window does not stop the app or a
   recording. Output goes to `data/app/server.log` (rotated to `server.log.1` past
   1 MiB). Startup creates any missing data folders, the app registry and an
   empty session index, exactly as `f1-telemetry-app` does. The launcher waits up
   to 30 seconds for the new app to answer with its identity, then opens the
   browser. If the app exits first, the last lines of its log are shown (exit 1).

The data folder is passed as a resolved real path; the app still refuses data
folders with symbolic-link components.

## Stopping

Stop (or `Start F1 Telemetry.command --stop`) sends `POST /api/app/v1/shutdown`
to the app named in `data/app/server.json`, with the same Origin and per-run
CSRF token checks as every other app mutation. The app refuses with a message
while a connection check, recording, verification, analysis or index rebuild is
running: stop or cancel it on Record or Sessions first. Otherwise it stops
serving, runs the same graceful close as Ctrl+C or SIGTERM (stop and wait for
any worker, release the server lock), removes `server.json` and exits. Stopping
an app that is not running says so and succeeds.

An app started with `f1-telemetry-app` from Terminal can also be stopped this
way, or with Ctrl+C as before. Apps created in tests through `create_app()`
without the server loop refuse shutdown requests.

## The server file

`data/app/server.json` is written atomically, owner-only (mode 0600), after the
HTTP port is bound, and removed on shutdown only while it still describes that
run. It holds the app name, the per-run instance identifier, the port, the
process ID and that run's CSRF token, so only the user's own account can ask the
app to stop. The launcher never signals the recorded process ID; a stale file
from a crash is ignored because the identity check fails, and the next start
replaces it.

## Options

From Terminal: `"./Start F1 Telemetry.command" --port 8766 --data-dir /path/to/data --no-browser`.
`--data-dir` and `--port` mean the same as for `f1-telemetry-app`.

## Not covered

No installer, app bundle, login item, auto-update or release packaging. Safari
is not opened specially: the default browser is used.
