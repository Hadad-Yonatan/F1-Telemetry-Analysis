"""The double-click launcher: clean start, reuse, shutdown, port conflicts and missing setup.

Every app here runs on a free loopback port with a temporary data folder, never the
user's app on 8765, and each test stops what it started.
"""

import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

from f1_telemetry import app_analysis, app_launcher
from f1_telemetry.app_runtime import TERMINAL, RecordingRuntime
from f1_telemetry.local_app import APP_NAME, create_app
from tests.test_app_lap_selection import write_laps
from tests.test_app_runtime import free_port, wait_for

CHECKOUT = Path(__file__).resolve().parent.parent
SOURCE = CHECKOUT / "src"
START = CHECKOUT / "Start F1 Telemetry.command"
STOP = CHECKOUT / "Stop F1 Telemetry.command"


def free_tcp_port():
    with socket.socket() as tcp:
        tcp.bind(("127.0.0.1", 0))
        return tcp.getsockname()[1]


def launch(*args, python=None, flags=(), timeout=60, env=None):
    environment = {**os.environ, "PYTHONPATH": str(SOURCE), **(env or {})}
    return subprocess.run([python or sys.executable, *flags, "-m", "f1_telemetry.app_launcher", *args],
                          capture_output=True, text=True, env=environment, stdin=subprocess.DEVNULL,
                          timeout=timeout, cwd=CHECKOUT)


class LauncherProcessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="t10-launcher-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "data"
        self.port = free_tcp_port()

    def start(self, data=None, port=None):
        data = data or self.data
        result = launch("--data-dir", str(data), "--port", str(port or self.port), "--no-browser")
        if (data / "app" / "server.json").exists():
            self.addCleanup(self.ensure_stopped, data)
        return result

    def ensure_stopped(self, data):
        document = app_launcher.read_server_file(data)
        if document is None:
            return
        launch("--data-dir", str(data), "--stop")
        if app_launcher.read_server_file(data) is not None:
            os.kill(document["pid"], signal.SIGTERM)  # Only a test-started app that ignored --stop.

    def server_file(self, data=None):
        return json.loads(((data or self.data) / "app" / "server.json").read_text())

    def test_clean_root_start_initialises_data_and_serves_the_app(self):
        self.assertFalse(self.data.exists())
        result = self.start()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"The telemetry app is running: http://127.0.0.1:{self.port}", result.stdout)
        for path in ("app", "captures", "library"):
            self.assertTrue((self.data / path).is_dir(), path)
        self.assertTrue((self.data / "library" / "telemetry.sqlite3").is_file())
        info = self.server_file()
        self.assertEqual((info["app"], info["port"]), (APP_NAME, self.port))
        self.assertEqual(stat.S_IMODE((self.data / "app" / "server.json").stat().st_mode), 0o600)
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/") as page:
            self.assertEqual(page.status, 200)
            self.assertIn("Record a Time Trial", page.read().decode())
        self.assertEqual(app_launcher.identity(self.port)["instance"], info["instance"])

    def test_repeated_launch_reuses_the_running_app(self):
        self.assertEqual(self.start().returncode, 0)
        first = self.server_file()
        # Another port on the second launch does not start a second app for the same data folder.
        again = self.start(port=free_tcp_port())
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn(f"already running: http://127.0.0.1:{self.port}", again.stdout)
        self.assertEqual(self.server_file(), first)
        os.kill(first["pid"], 0)

    def test_stop_shuts_down_gracefully_and_removes_the_server_file(self):
        self.assertEqual(self.start().returncode, 0)
        pid = self.server_file()["pid"]
        stopped = launch("--data-dir", str(self.data), "--stop")
        self.assertEqual(stopped.returncode, 0, stopped.stdout)
        self.assertIn("Stopped.", stopped.stdout)
        self.assertFalse((self.data / "app" / "server.json").exists())
        self.assertFalse(app_launcher.port_open(self.port))
        self.assertTrue(wait_for(lambda: not alive(pid), timeout=10))
        self.assertIn("Local telemetry app stopped.", (self.data / "app" / "server.log").read_text())
        # Stopping again is harmless, and a fresh launch starts a new instance.
        self.assertIn("not running", launch("--data-dir", str(self.data), "--stop").stdout)
        self.assertEqual(self.start().returncode, 0)
        self.assertNotEqual(self.server_file()["pid"], pid)

    def test_proxy_settings_never_route_loopback_requests(self):
        # An unreachable proxy for every scheme: identity checks and Stop must still reach the app directly.
        proxy = {name: "http://proxy.invalid:9" for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY")}
        proxy.update(no_proxy="", NO_PROXY="")
        started = launch("--data-dir", str(self.data), "--port", str(self.port), "--no-browser", env=proxy)
        self.addCleanup(self.ensure_stopped, self.data)
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        again = launch("--data-dir", str(self.data), "--port", str(self.port), "--no-browser", env=proxy)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn("already running", again.stdout)
        stopped = launch("--data-dir", str(self.data), "--stop", env=proxy)
        self.assertEqual(stopped.returncode, 0, stopped.stdout)
        self.assertIn("Stopped.", stopped.stdout)
        self.assertFalse(app_launcher.port_open(self.port))

    def test_foreign_process_on_the_port_is_never_reused(self):
        foreign = HTTPServer(("127.0.0.1", 0), ForeignHandler)
        threading.Thread(target=foreign.serve_forever, daemon=True).start()
        self.addCleanup(foreign.server_close)
        self.addCleanup(foreign.shutdown)
        port = foreign.server_address[1]
        result = self.start(port=port)
        self.assertEqual(result.returncode, app_launcher.EXIT_PORT, result.stdout)
        self.assertIn(f"Port {port} is in use by another program, not the telemetry app", result.stdout)
        self.assertIn(f"--port {port + 1}", result.stdout)
        self.assertFalse(self.data.exists())

    def test_silent_tcp_listener_is_treated_as_foreign(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            result = self.start(port=listener.getsockname()[1])
        self.assertEqual(result.returncode, app_launcher.EXIT_PORT, result.stdout)
        self.assertIn("not the telemetry app", result.stdout)

    def test_this_app_for_another_data_folder_is_not_reused(self):
        self.assertEqual(self.start().returncode, 0)
        other = self.root / "other"
        result = self.start(data=other)
        self.assertEqual(result.returncode, app_launcher.EXIT_PORT, result.stdout)
        self.assertIn("Another copy of the telemetry app is already using port", result.stdout)
        self.assertFalse(other.exists())

    def test_missing_python_packages_give_the_setup_command_and_install_nothing(self):
        # -S hides site-packages: the same interpreter without Flask or f1-packets installed.
        result = launch("--data-dir", str(self.data), "--port", str(self.port), "--no-browser", flags=("-S",))
        self.assertEqual(result.returncode, app_launcher.EXIT_SETUP, result.stdout + result.stderr)
        self.assertIn("Flask, f1-packets not installed", result.stdout)
        self.assertIn("-m pip install -e '.[library]'", result.stdout)
        self.assertIn("nothing is installed automatically", result.stdout)
        self.assertFalse(self.data.exists())
        self.assertFalse(app_launcher.port_open(self.port))

    def test_command_file_without_a_virtual_environment_prints_the_setup_steps(self):
        checkout = self.root / "checkout"
        checkout.mkdir()
        for script in (START, STOP):
            shutil.copy2(script, checkout / script.name)
            result = subprocess.run([str(checkout / script.name)], capture_output=True, text=True,
                                    stdin=subprocess.DEVNULL, timeout=30)
            self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
            self.assertIn(f"{checkout}/.venv was not found", result.stdout)
            self.assertIn("python3 -m venv .venv", result.stdout)
            self.assertIn(".venv/bin/python -m pip install -e '.[library]'", result.stdout)
        self.assertEqual(sorted(path.name for path in checkout.iterdir()), sorted((START.name, STOP.name)))

    def test_command_files_are_executable_and_run_the_launcher(self):
        for script in (START, STOP):
            self.assertTrue(os.access(script, os.X_OK), script.name)
        self.assertIn("app_launcher --stop", STOP.read_text())
        if not (CHECKOUT / ".venv" / "bin" / "python").exists():
            self.skipTest("this checkout has no .venv for the double-click path")
        result = subprocess.run([str(START), "--data-dir", str(self.data), "--port", str(self.port), "--no-browser"],
                                capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        if (self.data / "app" / "server.json").exists():
            self.addCleanup(self.ensure_stopped, self.data)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        stopped = subprocess.run([str(STOP), "--data-dir", str(self.data)], capture_output=True, text=True,
                                 stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        self.assertFalse(app_launcher.port_open(self.port))

    def test_app_that_fails_to_start_shows_its_log(self):
        self.data.mkdir()
        (self.data / "captures").symlink_to(self.root)  # The app rejects symbolic links in its data folder.
        result = self.start()
        self.assertEqual(result.returncode, app_launcher.EXIT_FAILED, result.stdout)
        self.assertIn("The app did not start", result.stdout)
        self.assertIn("symbolic links", result.stdout)
        self.assertIsNone(app_launcher.read_server_file(self.data))


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A stopped child of another process may linger as a zombie until reaped: treat it as gone.
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


class ForeignHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"schema_version": 1, "data": {"app": "something-else"}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class ShutdownEndpointTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="t10-shutdown-")
        self.addCleanup(temp.cleanup)
        self.runtime = RecordingRuntime(Path(temp.name).resolve() / "data", udp_port=free_port(), connection_timeout=5)
        self.addCleanup(self.runtime.close)
        self.app = create_app(self.runtime)
        self.client = self.app.test_client()
        self.headers = {"Origin": "http://localhost", "X-CSRF-Token": self.app.extensions["app_instance"]["csrf_token"]}

    def post(self, path, payload=None, headers=None):
        return self.client.post(path, json={} if payload is None else payload,
                                headers=self.headers if headers is None else headers)

    def test_identity_names_the_app_and_this_instance(self):
        data = self.client.get("/api/app/v1/instance").json["data"]
        self.assertEqual(data, {"app": APP_NAME, "instance": self.app.extensions["app_instance"]["instance"]})

    def test_shutdown_requires_origin_and_token(self):
        self.app.extensions["request_shutdown"] = stop = Mock()
        self.assertEqual(self.post("/api/app/v1/shutdown", headers={"Origin": "http://localhost"}).status_code, 403)
        self.assertEqual(self.post("/api/app/v1/shutdown", headers={"X-CSRF-Token": self.headers["X-CSRF-Token"]}).status_code, 403)
        self.assertEqual(self.post("/api/app/v1/shutdown", payload={"now": True}).status_code, 400)
        stop.assert_not_called()

    def test_shutdown_is_refused_without_a_server_loop(self):
        answer = self.post("/api/app/v1/shutdown")
        self.assertEqual(answer.status_code, 409)
        self.assertIn("stop it where it runs", answer.json["error"]["message"])

    def test_shutdown_is_refused_while_an_operation_runs_then_accepted(self):
        self.app.extensions["request_shutdown"] = stop = Mock()
        job = self.post("/api/app/v1/probe", {"request_id": uuid.uuid4().hex}).json["data"]["job"]
        self.assertNotIn(job["state"], TERMINAL)
        refused = self.post("/api/app/v1/shutdown")
        self.assertEqual(refused.status_code, 409)
        self.assertIn("Stop or cancel it first", refused.json["error"]["message"])
        stop.assert_not_called()
        self.post(f"/api/app/v1/jobs/{job['id']}/stop")
        self.assertTrue(wait_for(lambda: self.runtime.status()["state"] in TERMINAL, timeout=10))
        accepted = self.post("/api/app/v1/shutdown")
        self.assertEqual(accepted.status_code, 202)
        stop.assert_called_once_with()


class ShutdownDuringBackgroundJobTests(unittest.TestCase):
    def test_shutdown_is_refused_while_an_analysis_runs_then_accepted(self):
        temp = tempfile.TemporaryDirectory(prefix="t10-shutdown-bg-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        hold = root / "hold"
        holding = patch.dict(os.environ, {app_analysis.TEST_HOLD_ENV: str(hold)})
        holding.start()
        self.addCleanup(holding.stop)
        runtime = RecordingRuntime(root / "data", udp_port=free_port(), connection_timeout=5)
        self.addCleanup(runtime.close)
        app = create_app(runtime)
        app.extensions["request_shutdown"] = stop = Mock()
        client = app.test_client()
        headers = {"Origin": "http://localhost", "X-CSRF-Token": app.extensions["app_instance"]["csrf_token"]}
        write_laps(runtime.captures / "monza-hotlap.f1cap")
        capture_id = client.get("/api/app/v1/captures").json["data"]["captures"][0]["id"]

        def run(action):
            job = client.post(f"/api/app/v1/captures/{capture_id}/{action}", headers=headers,
                              json={"request_id": uuid.uuid4().hex}).json["data"]["job"]
            return job

        def finished(job):
            return wait_for(lambda: (now := client.get(f"/api/app/v1/jobs/{job['id']}").json["data"]["job"])
                            and now["state"] in TERMINAL and now, timeout=30)

        self.assertEqual(finished(run("verify"))["state"], "completed")
        hold.touch()
        job = run("analyze")
        self.assertIsNotNone(runtime.background_status())
        self.assertIsNone(runtime.status())  # No recording kind is active: only the background branch refuses.
        refused = client.post("/api/app/v1/shutdown", headers=headers, json={})
        self.assertEqual(refused.status_code, 409)
        self.assertIn("Stop or cancel it first", refused.json["error"]["message"])
        stop.assert_not_called()
        hold.unlink()
        self.assertEqual(finished(job)["state"], "ready")
        self.assertTrue(wait_for(lambda: runtime.background_status() is None, timeout=10))
        accepted = client.post("/api/app/v1/shutdown", headers=headers, json={})
        self.assertEqual(accepted.status_code, 202)
        stop.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
