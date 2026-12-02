"""Start, reopen or stop the local app for a developer checkout (used by the .command files).

Standard library only, so a checkout without Flask still gets an actionable setup
message instead of an import error. See docs/launcher-v1.md.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Sequence

APP_NAME = "f1-telemetry-app"  # Must match local_app.APP_NAME.
SERVER_FILE = "server.json"
LOG_FILE = "server.log"
LOG_LIMIT = 1024 * 1024
REQUIRED = (("flask", "Flask"), ("f1", "f1-packets"))
SOURCE = Path(__file__).resolve().parent.parent  # .../src when run from a checkout

# Loopback only: never send these requests (or the run's CSRF token) through a configured proxy.
LOOPBACK = urllib.request.build_opener(urllib.request.ProxyHandler({}))

EXIT_OK, EXIT_FAILED, EXIT_PORT, EXIT_SETUP = 0, 1, 2, 3


def say(message: str = "") -> None:
    print(message, flush=True)


def missing_setup(find_spec=importlib.util.find_spec) -> list[str]:
    """Distribution names of required packages this Python cannot import."""
    return [name for module, name in REQUIRED if find_spec(module) is None]


def setup_message(missing: Sequence[str]) -> str:
    checkout = SOURCE.parent
    return (f"This checkout is not fully set up: {', '.join(missing)} not installed for {sys.executable}.\n"
            "Install the app's dependencies once (nothing is installed automatically), then launch again:\n\n"
            f"  cd \"{checkout}\"\n"
            f"  \"{sys.executable}\" -m pip install -e '.[library]'\n")


def http_json(url: str, *, method: str = "GET", headers: dict | None = None, timeout: float = 2.0):
    """(status, decoded JSON or None). Raises OSError when nothing answers over HTTP."""
    data = b"{}" if method == "POST" else None
    request = urllib.request.Request(url, data=data, method=method, headers={
        "Accept": "application/json", **({"Content-Type": "application/json"} if data else {}), **(headers or {})})
    try:
        with LOOPBACK.open(request, timeout=timeout) as answer:
            status, body = answer.status, answer.read(65536)
    except urllib.error.HTTPError as error:
        status, body = error.code, error.read(65536)
    try:
        return status, json.loads(body)
    except ValueError:
        return status, None


def identity(port: int) -> dict | None:
    """This app's identity on a loopback port, or None if the port runs something else (or nothing)."""
    try:
        status, document = http_json(f"http://127.0.0.1:{port}/api/app/v1/instance")
    except (OSError, ValueError):
        return None
    data = document.get("data") if status == 200 and isinstance(document, dict) else None
    if isinstance(data, dict) and data.get("app") == APP_NAME and isinstance(data.get("instance"), str):
        return data
    return None


def older_app(port: int) -> bool:
    """A copy of this app without the identity endpoint (an older version) answers on the port."""
    try:
        status, document = http_json(f"http://127.0.0.1:{port}/api/app/v1/status")
    except (OSError, ValueError):
        return False
    return status == 200 and isinstance(document, dict) and document.get("schema_version") == 1 \
        and isinstance(document.get("data"), dict) and "job" in document["data"]


def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def read_server_file(data_dir: Path) -> dict | None:
    try:
        document = json.loads((data_dir / "app" / SERVER_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(document, dict) or document.get("app") != APP_NAME:
        return None
    if not isinstance(document.get("port"), int) or not isinstance(document.get("instance"), str):
        return None
    return document


def running(data_dir: Path) -> dict | None:
    """The app serving this data folder: its server file, confirmed by the live instance identifier."""
    document = read_server_file(data_dir)
    if document is None:
        return None
    live = identity(document["port"])
    return document if live is not None and live["instance"] == document["instance"] else None


def port_conflict(port: int) -> str | None:
    """Why the port cannot be used, or None when it is free."""
    if not port_open(port):
        return None
    url = f"http://127.0.0.1:{port}"
    if identity(port) is not None or older_app(port):
        return (f"Another copy of the telemetry app is already using port {port} ({url}), for a different "
                "data folder or from an older version, so this launcher will not reuse it.\n"
                f"Open {url} to use that copy, or quit it (Stop F1 Telemetry.command in its checkout, or Ctrl+C "
                "where it was started from Terminal) and launch again.\n"
                f"To run this checkout alongside it, choose another port: --port {port + 1}")
    return (f"Port {port} is in use by another program, not the telemetry app, so it was not opened.\n"
            f"Quit that program and launch again, or choose another port: --port {port + 1}\n"
            f"To see what is using it: lsof -nP -iTCP:{port} -sTCP:LISTEN")


def open_log(data_dir: Path):
    state = data_dir / "app"
    state.mkdir(parents=True, exist_ok=True)
    log = state / LOG_FILE
    try:
        if log.stat().st_size > LOG_LIMIT:
            os.replace(log, state / (LOG_FILE + ".1"))
    except FileNotFoundError:
        pass
    return log, open(log, "a", encoding="utf-8")


def log_tail(log: Path, lines: int = 12) -> str:
    try:
        return "\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


def start(data_dir: Path, port: int, timeout: float) -> dict | None:
    log, handle = open_log(data_dir)
    handle.write(f"\n--- launcher start {time.strftime('%Y-%m-%d %H:%M:%S')} port {port} ---\n")
    handle.flush()
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(filter(None, (str(SOURCE), environment.get("PYTHONPATH"))))
    with handle:
        # Own session: closing the Terminal window does not stop the app (or a recording).
        child = subprocess.Popen([sys.executable, "-m", "f1_telemetry.local_app", "--data-dir", str(data_dir),
                                  "--port", str(port)], stdin=subprocess.DEVNULL, stdout=handle,
                                 stderr=subprocess.STDOUT, env=environment, start_new_session=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if child.poll() is not None:
            say("The app did not start. Last lines of its log:\n")
            say(log_tail(log))
            say(f"\nFull log: {log}")
            return None
        document = running(data_dir)
        if document is not None and document.get("pid") == child.pid:
            return document
        time.sleep(0.2)
    child.terminate()  # Our own child that never answered; never a PID read from a file.
    try:
        child.wait(10)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()
    say(f"The app did not answer within {timeout:g} seconds and was stopped. Log: {log}")
    return None


def stop(data_dir: Path, timeout: float) -> int:
    document = running(data_dir)
    if document is None:
        say("The telemetry app is not running for this data folder.")
        return EXIT_OK
    url = f"http://127.0.0.1:{document['port']}"
    try:
        status, answer = http_json(f"{url}/api/app/v1/shutdown", method="POST", timeout=5,
                                   headers={"Origin": url, "X-CSRF-Token": str(document.get("csrf_token", ""))})
    except OSError:
        status, answer = 0, None
    if status != 202:
        error = answer.get("error", {}) if isinstance(answer, dict) else {}
        say(f"The app did not stop: {error.get('message') or 'no answer'}")
        return EXIT_FAILED
    say("Stopping the telemetry app…")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if identity(document["port"]) is None and read_server_file(data_dir) is None:
            say("Stopped.")
            return EXIT_OK
        time.sleep(0.2)
    say("The app accepted the request but is still closing. Check again in a moment.")
    return EXIT_FAILED


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Start or reopen the local F1 25 telemetry app, or stop it.")
    parser.add_argument("--data-dir", type=Path, default=Path("data"),
                        help="data folder (default: data in the current folder)")
    parser.add_argument("--port", type=int, default=8765, help="HTTP port for a new app (default 8765)")
    parser.add_argument("--stop", action="store_true", help="quit the running app for this data folder")
    parser.add_argument("--no-browser", action="store_true", help="do not open the browser")
    parser.add_argument("--timeout", type=float, default=30.0, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("HTTP port must be between 1 and 65535")
    missing = missing_setup()
    if missing:
        say(setup_message(missing))
        return EXIT_SETUP
    try:
        data_dir = args.data_dir.resolve()  # The app requires a real directory path without symbolic links.
        if data_dir.exists() and not data_dir.is_dir():
            say(f"{data_dir} is not a folder.")
            return EXIT_FAILED
        if args.stop:
            return stop(data_dir, args.timeout)
        document = running(data_dir)
        if document is not None:
            url = f"http://127.0.0.1:{document['port']}"
            say(f"The telemetry app is already running: {url}")
        else:
            conflict = port_conflict(args.port)
            if conflict:
                say(conflict)
                return EXIT_PORT
            say(f"Starting the telemetry app for {data_dir} …")
            document = start(data_dir, args.port, args.timeout)
            if document is None:
                return EXIT_FAILED
            url = f"http://127.0.0.1:{document['port']}"
            say(f"The telemetry app is running: {url}\n"
                "It keeps running after you close this window. To quit it, double-click "
                "“Stop F1 Telemetry.command” (an operation in progress must be stopped first).")
    except OSError as error:
        say(f"Could not launch the app: {error}")
        return EXIT_FAILED
    if not args.no_browser:
        webbrowser.open(url)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
