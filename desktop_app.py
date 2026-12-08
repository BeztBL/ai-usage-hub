"""Cross-platform Windows & Linux desktop launcher, system tray host, and loopback dashboard."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
import webbrowser

from compat import atomic_write_text as atomic_text, file_lock as lock
import engine
from win_tray import start_windows_tray

IS_WINDOWS = os.name == "nt"
SOURCE = Path(__file__).resolve().parent
DATA = Path(engine.BASE_DIR)
PROGRAM = DATA / "program"
STATE = DATA / ".dashboard-session.json"
INSTANCE = DATA / ".dashboard.lock"
WIN_STARTUP_VBS = (
    Path(os.environ.get("APPDATA") or (Path.home() / "AppData/Roaming"))
    / "Microsoft/Windows/Start Menu/Programs/Startup/AIUsageHub.vbs"
)
AUTOSTART = (Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") /
             "autostart/io.github.ai-usage-hub.desktop")
SHORTCUT = (Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") /
            "applications/io.github.ai-usage-hub.desktop")
OPENER = build_opener(ProxyHandler({}))
MAX_UPLOAD = 100 * 1024 * 1024
MAX_LOG_BYTES = 1024 * 1024


def icon_path():
    candidate = SOURCE / "assets" / "app.png"
    return candidate if candidate.is_file() else SOURCE / "app.png"


def pythonw_executable():
    if IS_WINDOWS:
        pw = Path(sys.executable).with_name("pythonw.exe")
        if pw.is_file():
            return str(pw)
    return sys.executable


def is_autostart_enabled():
    return WIN_STARTUP_VBS.is_file() if IS_WINDOWS else AUTOSTART.is_file()


def set_windows_autostart(enabled):
    if not enabled:
        WIN_STARTUP_VBS.unlink(missing_ok=True)
        return
    target_script = (PROGRAM / "desktop_app.py") if (PROGRAM / "desktop_app.py").is_file() else Path(__file__).resolve()
    pyw = pythonw_executable().replace('"', '""')
    scr = str(target_script).replace('"', '""')
    vbs = (
        'Set WshShell = CreateObject("WScript.Shell")\r\n'
        f'WshShell.Run """{pyw}"" -B ""{scr}"" --background", 0, False\r\n'
    )
    atomic_text(WIN_STARTUP_VBS, vbs, 0o644)


def desktop_quote(path):
    if "\n" in str(path) or "\r" in str(path):
        raise ValueError("Unsupported newline in install path")
    escaped = str(path).replace("%", "%%").replace("\\", "\\\\\\\\")
    for char in ('"', "$", "`"):
        escaped = escaped.replace(char, "\\\\" + char)
    return '"' + escaped + '"'


def shortcut(path, background=False):
    command = desktop_quote(PROGRAM / "start") + (" --background" if background else "")
    icon = str(PROGRAM / "app.png").replace("\\", "\\\\")
    atomic_text(path, "\n".join([
        "[Desktop Entry]", "Type=Application", "Name=AI Coding Usage Hub",
        "Comment=Local AI coding usage dashboard", f"Exec={command}", f"Icon={icon}",
        "Terminal=false", "Categories=Development;Utility;", "",
    ]), 0o644)


def state():
    try:
        saved = json.loads(STATE.read_text(encoding="utf-8"))
        port, token = saved["port"], saved["token"]
        if type(port) is int and 0 < port <= 65535 and isinstance(token, str) and len(token) == 43:
            return f"http://127.0.0.1:{port}", token
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def send(endpoint, route, method="GET", timeout=2):
    url, token = endpoint
    request = Request(url + route, method=method, headers={"Authorization": "Bearer " + token})
    with OPENER.open(request, timeout=timeout) as response:
        return response.read()


def stop():
    for _ in range(150):
        try:
            with lock(INSTANCE, wait=False):
                return
        except BlockingIOError:
            running = state()
            if running:
                try:
                    send(running, "/api/quit", "POST", timeout=0.2)
                except (URLError, TimeoutError, OSError):
                    pass
            time.sleep(0.2)
    raise RuntimeError("The old AI Usage Hub is still running. Close it and retry the upgrade.")


class Dashboard(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.token = secrets.token_urlsafe(32)
        self.expected_host = "127.0.0.1:" + str(self.server_port)
        self.engine_lock = threading.Lock()
        self.stopping = threading.Event()

    def quit(self):
        if not self.stopping.is_set():
            self.stopping.set()
            threading.Thread(target=self.finish, daemon=True).start()

    def finish(self):
        with self.engine_lock:
            self.shutdown()


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, *_):
        pass

    def reply(self, status, body=b"", content="text/plain; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", content)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                         "style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def json(self, value):
        self.reply(200, json.dumps(value, ensure_ascii=False, allow_nan=False).encode(), "application/json; charset=utf-8")

    def valid_host(self):
        valid = self.headers.get("Host") == self.server.expected_host
        if not valid:
            self.reply(403, b"Invalid host.")
        return valid

    def authorized(self):
        origin = self.headers.get("Origin")
        same_site = origin in (None, "http://" + self.server.expected_host)
        supplied = (self.headers.get("Authorization") or "").encode("utf-8")
        expected = ("Bearer " + self.server.token).encode()
        if same_site and secrets.compare_digest(supplied, expected):
            return True
        self.reply(403, b"Open AI Usage Hub from its application shortcut to unlock this tab.")
        return False

    def do_GET(self):
        if not self.valid_host():
            return
        route = urlsplit(self.path).path
        if route == "/":
            return self.reply(200, (SOURCE / "dashboard.html").read_bytes(), "text/html; charset=utf-8")
        if route == "/favicon.ico":
            ico = icon_path()
            return self.reply(200, ico.read_bytes() if ico.is_file() else b"", "image/png")
        if not self.authorized():
            return
        if route == "/api/health":
            return self.reply(200, b"ok")
        if route == "/api/pricing":
            return self.reply(200, Path(engine.PRICING_PATH).read_bytes(), "application/json")
        if route == "/api/report":
            return self.use_engine(lambda: self.reply(
                200, Path(engine.write_html_report(
                    engine.compute_payload(include_xai_events=True, include_conversations=True)
                )).read_bytes(),
                "text/html; charset=utf-8"))
        self.reply(404, b"Unknown route.")

    def do_POST(self):
        if not self.valid_host() or not self.authorized():
            return
        route = urlsplit(self.path)
        if route.path == "/api/quit":
            self.reply(200, b"ok")
            return self.server.quit()
        if route.path == "/api/usage":
            return self.use_engine(lambda: self.usage(force=route.query == "sync=1"))
        if route.path == "/api/import":
            return self.use_engine(self.import_file)
        if route.path == "/api/autostart":
            return self.use_engine(self.autostart)
        self.reply(404, b"Unknown route.")

    def usage(self, force):
        payload = engine.compute_payload(force_or_sync=force)
        payload["launchAtLogin"] = is_autostart_enabled()
        self.json(payload)

    def use_engine(self, task):
        with self.server.engine_lock:
            if self.server.stopping.is_set():
                return self.reply(503, b"AI Usage Hub is closing.")
            try:
                os.environ["AI_USAGE_HUB_LAUNCH_AT_LOGIN"] = "1" if is_autostart_enabled() else "0"
                task()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except (OSError, ValueError, engine.csv.Error, engine.sqlite3.Error) as error:
                self.reply(400, str(error).encode("utf-8", errors="replace"))

    def body(self, limit, consume):
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= limit:
            raise ValueError("Invalid request size.")
        while length:
            chunk = self.rfile.read(min(length, 65536))
            if not chunk:
                raise ValueError("The upload stopped early.")
            consume(chunk)
            length -= len(chunk)

    def import_file(self):
        staged = None
        try:
            with tempfile.NamedTemporaryFile(dir=DATA, suffix=".csv", delete=False) as upload:
                staged = Path(upload.name)
                self.body(MAX_UPLOAD, upload.write)
                upload.flush()
            self.json(engine.import_xai_csv(str(staged)))
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)

    def autostart(self):
        value = bytearray()
        self.body(10, value.extend)
        enabled = json.loads(value)
        if not isinstance(enabled, bool):
            raise ValueError("Invalid preference.")
        if IS_WINDOWS:
            set_windows_autostart(enabled)
        elif enabled:
            shortcut(AUTOSTART, background=True)
        else:
            AUTOSTART.unlink(missing_ok=True)
        self.json({"enabled": enabled})


def find_windows_app_browser():
    candidates = [
        shutil.which("msedge"),
        os.path.join(os.environ.get("ProgramFiles(x86)") or "", "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("ProgramFiles") or "", "Microsoft", "Edge", "Application", "msedge.exe"),
        shutil.which("chrome"),
        os.path.join(os.environ.get("ProgramFiles") or "", "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA") or "", "Google", "Chrome", "Application", "chrome.exe"),
    ]
    return next((p for p in candidates if p and os.path.isfile(p)), None)


def open_dashboard_url(url):
    if IS_WINDOWS:
        browser = find_windows_app_browser()
        if browser:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            subprocess.Popen(
                [browser, f"--app={url}", "--window-size=450,780"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            return
        webbrowser.open(url)
        return
    opener = shutil.which("xdg-open")
    if opener and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        subprocess.Popen([opener, url], stdin=subprocess.DEVNULL, start_new_session=True)
    else:
        print("Open this URL in a browser on this machine:\n" + url)


def open_local_report():
    try:
        report_path = engine.write_html_report(
            engine.compute_payload(include_xai_events=True, include_conversations=True)
        )
        webbrowser.open(Path(report_path).resolve().as_uri())
    except Exception:
        pass


def serve():
    try:
        with lock(INSTANCE, wait=False), Dashboard() as server:
            if not Path(engine.PRICING_PATH).exists():
                atomic_text(Path(engine.PRICING_PATH), (SOURCE / "pricing.default.json").read_text(encoding="utf-8"))
            atomic_text(STATE, json.dumps({"port": server.server_port, "token": server.token}))
            dash_url = f"http://127.0.0.1:{server.server_port}/#key={server.token}"
            if IS_WINDOWS and os.environ.get("AI_USAGE_HUB_NO_TRAY") != "1":
                start_windows_tray(
                    on_open=lambda: open_dashboard_url(dash_url),
                    on_report=open_local_report,
                    on_quit=server.quit,
                )
            try:
                server.serve_forever(poll_interval=0.2)
            finally:
                STATE.unlink(missing_ok=True)
    except BlockingIOError:
        pass


def launch(background=False, url_only=False):
    log = DATA / "dashboard.log"
    try:
        if log.is_file() and log.stat().st_size > MAX_LOG_BYTES:
            log.replace(DATA / "dashboard.log.1")
    except OSError:
        pass
    running = state()
    if running:
        try:
            send(running, "/api/health")
        except (OSError, URLError):
            running = None
    if not running:
        popen_kwargs = {"stdin": subprocess.DEVNULL, "cwd": SOURCE}
        if IS_WINDOWS:
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            )
            interp = pythonw_executable()
        else:
            popen_kwargs["start_new_session"] = True
            interp = sys.executable
        with log.open("ab") as output:
            subprocess.Popen([interp, "-B", __file__, "--serve"], stdout=output, stderr=output, **popen_kwargs)
        for _ in range(100):
            time.sleep(0.1)
            running = state()
            if running:
                try:
                    send(running, "/api/health", timeout=0.3)
                    break
                except (OSError, URLError):
                    running = None
    if not running:
        raise RuntimeError("The dashboard did not start. See " + str(log))
    if not background:
        url = running[0] + "/#key=" + running[1]
        if url_only:
            print(url)
            return
        open_dashboard_url(url)


def install(stage):
    stage = stage.resolve(strict=True)
    if stage.parent != DATA.resolve() or not (stage / "start").is_file():
        raise ValueError("The install folder is invalid.")
    backup = DATA / ".previous-program"
    with lock(DATA / ".install.lock"):
        stop()
        with lock(INSTANCE, wait=False):
            if backup.exists():
                if PROGRAM.exists():
                    shutil.rmtree(backup)
                else:
                    backup.replace(PROGRAM)
            if PROGRAM.exists():
                PROGRAM.replace(backup)
            try:
                stage.replace(PROGRAM)
                shortcut(SHORTCUT)
            except Exception:
                if PROGRAM.exists():
                    PROGRAM.replace(stage)
                if backup.exists():
                    backup.replace(PROGRAM)
                raise
            if backup.exists():
                shutil.rmtree(backup)


def main():
    parser = argparse.ArgumentParser()
    switch = parser.add_mutually_exclusive_group()
    switch.add_argument("--serve", action="store_true")
    switch.add_argument("--stop", action="store_true")
    switch.add_argument("--background", action="store_true")
    switch.add_argument("--install-stage", type=Path)
    switch.add_argument("--url", "--no-browser", action="store_true",
                        help="start the dashboard if needed and print its private local URL")
    args = parser.parse_args()
    if not IS_WINDOWS:
        os.umask(0o077)
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.serve:
        serve()
    elif args.stop:
        stop()
    elif args.install_stage:
        install(args.install_stage)
    else:
        launch(args.background, url_only=args.url)


if __name__ == "__main__":
    main()
