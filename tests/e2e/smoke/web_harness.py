"""Chrome launcher, diagnostics collector, and mock HTTP handler for web_smoke.py."""

from __future__ import annotations

import contextlib
import http.server
import json
import os
import platform
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .cdp import CDPClient

EXTENSION_PREFIXES = ("chrome-extension://", "moz-extension://")

MOCK_STATUS: dict[str, Any] = {
    "name": "smoke-host",
    "platform": "darwin",
    "screenRecording": True,
    "accessibility": True,
    "virtualDisplays": True,
    "sameDevice": False,
    "displays": [],
    "language": "en",
    "update": None,
}


def find_chrome(explicit: str | None = None) -> str:
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    env_chrome = os.environ.get("CHROME")
    if env_chrome:
        candidates.append(env_chrome)

    system = platform.system()
    if system == "Darwin":
        candidates.extend([
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ])
    elif system == "Windows":
        for root in (
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ):
            if not root:
                continue
            candidates.append(os.path.join(root, "Google", "Chrome", "Application", "chrome.exe"))
            candidates.append(os.path.join(root, "Microsoft", "Edge", "Application", "msedge.exe"))
    else:
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
            found = shutil.which(name)
            if found:
                candidates.append(found)

    for path in candidates:
        if path and os.path.isfile(path):
            return path
    raise FileNotFoundError(
        "Could not locate Chrome/Chromium executable. Set CHROME env var or pass --chrome."
    )


def _tail_stderr(stderr_file: Path, max_lines: int = 20) -> str:
    try:
        lines = stderr_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    tail = "\n".join(lines[-max_lines:]).strip()
    return f"\nChrome stderr:\n{tail}" if tail else ""


def launch_chrome(
    chrome_path: str,
    profile_dir: Path,
    *,
    headed: bool = False,
    extra_flags: list[str] | None = None,
    startup_timeout: float = 30.0,
) -> tuple[subprocess.Popen[bytes], str]:
    flags = [
        chrome_path,
        *([] if headed else ["--headless=new"]),
        "--disable-extensions",
        "--no-first-run",
        "--no-default-browser-check",
        f"--user-data-dir={profile_dir}",
        "--remote-debugging-port=0",
        "--lang=en-US",
        "--window-size=1280,900",
    ]
    if extra_flags:
        flags.extend(extra_flags)
    if not headed and platform.system() == "Linux":
        flags.extend(["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"])
    flags.append("about:blank")

    stderr_file = profile_dir / "chrome-stderr.log"
    with stderr_file.open("wb") as stderr_handle:
        proc = subprocess.Popen(
            flags,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr_handle,
        )
    port_file = profile_dir / "DevToolsActivePort"
    deadline = time.monotonic() + startup_timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                f"Chrome exited unexpectedly with code {proc.returncode}{_tail_stderr(stderr_file)}"
            )
        if port_file.is_file():
            try:
                lines = port_file.read_text(encoding="utf-8").strip().splitlines()
                if len(lines) >= 2 and lines[0].isdigit():
                    return proc, f"ws://127.0.0.1:{lines[0]}{lines[1]}"
            except OSError:
                pass
        time.sleep(0.05)

    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=5.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=3.0)
            except Exception:
                pass
    raise TimeoutError(f"Timed out waiting for Chrome DevToolsActivePort{_tail_stderr(stderr_file)}")


def open_cdp_target(cdp: Any) -> tuple[str, str]:
    target_id = cdp.call("Target.createTarget", {"url": "about:blank"})["targetId"]
    sid = cdp.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})["sessionId"]
    cdp.call("Target.activateTarget", {"targetId": target_id})
    cdp.call("Page.enable", session_id=sid)
    cdp.call("Runtime.enable", session_id=sid)
    cdp.call("Network.enable", session_id=sid)
    return target_id, sid


def close_cdp_target(cdp: Any, target_id: str, sid: str, *, clear_touch: bool = False) -> None:
    try:
        cdp.call("Emulation.clearDeviceMetricsOverride", session_id=sid)
    except Exception:
        pass
    if clear_touch:
        try:
            cdp.call("Emulation.setTouchEmulationEnabled", {"enabled": False}, session_id=sid)
        except Exception:
            pass
    try:
        cdp.call("Target.closeTarget", {"targetId": target_id})
    except Exception:
        pass


def max_h264_level(sdp: str) -> int:
    levels = [
        int(m.group(1), 16)
        for m in re.finditer(
            r"profile-level-id=(?:42e0|4d00|4d40|640c|6400)([0-9a-f]{2})\b",
            sdp,
            re.I,
        )
    ]
    return max(levels, default=0)


LOOPBACK_JS = """
window.__answerLoopback = async (options, sessionID, {small, manual, bars, paused} = {}) => {
  window.__stopLoopbackVideo?.();
  const host = new RTCPeerConnection();
  window.__loopbackHostPc = host;
  host.ondatachannel = ({channel}) => { if (channel.label === 'input') window.__hostInput = channel; };
  const canvas = document.createElement('canvas');
  canvas.width = small ? 320 : 640;
  canvas.height = small ? 180 : 360;
  const ctx = canvas.getContext('2d');
  let tick = 0;
  const paint = () => {
    if (bars) {
      ['#000', '#fff', '#f00', '#0f0', '#00f'].forEach((color, i) => {
        ctx.fillStyle = color;
        ctx.fillRect(i * 128, 0, 128, 360);
      });
    } else {
      tick = (tick + 1) % 360;
      ctx.fillStyle = small ? (tick % 2 ? '#1188ff' : '#22cc88') : `hsl(${tick}, 70%, 45%)`;
      ctx.fillRect(0, 0, canvas.width, canvas.height);
    }
  };
  if (!manual) paint();
  const stream = canvas.captureStream(manual ? 0 : 15);
  const track = stream.getVideoTracks()[0];
  let timer;
  if (manual) {
    window.__startLoopbackVideo = () => {
      const frame = () => { paint(); track.requestFrame?.(); };
      frame();
      timer = setInterval(frame, 50);
    };
  } else {
    timer = setInterval(paint, 66);
  }
  window.__stopLoopbackVideo = () => {
    clearInterval(timer);
    for (const t of stream.getTracks()) t.stop();
    host.close();
    window.__stopLoopbackVideo = null;
    window.__startLoopbackVideo = null;
    window.__restoreTrack = null;
    window.__loopbackHostPc = null;
    window.__loopbackReady = false;
  };
  await host.setRemoteDescription({ type: 'offer', sdp: JSON.parse(options.body).sdp });
  const sender = host.addTrack(track, stream);
  const gathered = new Promise(resolve => {
    host.onicecandidate = e => { if (!e.candidate) resolve(); };
  });
  await host.setLocalDescription(await host.createAnswer());
  await gathered;
  if (paused) {
    await sender.replaceTrack(null);
    window.__restoreTrack = () => sender.replaceTrack(track);
  }
  window.__loopbackReady = true;
  return Response.json({ sessionID, sdp: host.localDescription.sdp });
};
window.addEventListener('pagehide', () => window.__stopLoopbackVideo?.());
"""

LOOPBACK_OFFER_JS = LOOPBACK_JS + """
(() => {
  const fetchApi = window.fetch;
  window.fetch = async (path, options) => {
    if (path !== '/api/offer') return fetchApi(path, options);
    return window.__answerLoopback(options, 'autoplay-loopback');
  };
})();
"""


def _wait_until(pred, msg, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(msg() if callable(msg) else msg)
        time.sleep(min(0.03, remaining))


def _wait_next(items: list[Any], before: int, msg: str, timeout: float = 8.0) -> Any:
    _wait_until(lambda: len(items) > before, msg, timeout)
    return items[-1]


def assert_no_browser_errors(
    diag: Diagnostics,
    label: str,
    allowed_http: tuple[str, ...] = (),
) -> None:
    with diag.lock:
        http_errs = [e for e in diag.http_errors if not any(tok in e for tok in allowed_http)]
        errors = (
            [f"console.error: {e}" for e in diag.console_errors]
            + [f"pageerror: {e}" for e in diag.page_errors]
            + [f"http: {e}" for e in http_errs]
        )
    if errors:
        raise RuntimeError(f"[{label}] Unexpected browser errors: {errors!r}")


@contextlib.contextmanager
def cdp_case(ws_url: str, init_script: str | None = None, *, timeout: float = 15.0):
    cdp = CDPClient(ws_url, timeout=timeout, handshake_timeout=timeout)
    target, session = open_cdp_target(cdp)
    diag = Diagnostics()
    cdp.on_event(diag.handle_event)
    try:
        if init_script is not None:
            cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": init_script}, session_id=session)
        yield cdp, target, session, diag
    finally:
        try:
            cdp.evaluate("window.__stopLoopbackVideo?.()", session)
        except Exception:
            pass
        close_cdp_target(cdp, target, session)
        cdp.close()


def _is_extension_url(url: str | None) -> bool:
    return bool(url) and any(url.startswith(p) for p in EXTENSION_PREFIXES)


def _stack_has_extension(stack: dict[str, Any] | None) -> bool:
    while stack:
        for frame in stack.get("callFrames") or []:
            if _is_extension_url(frame.get("url")):
                return True
        stack = stack.get("parent")
    return False


@dataclass
class Diagnostics:
    console_errors: list[str] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)
    http_errors: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def handle_event(self, method: str, params: dict[str, Any]) -> None:
        if method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            if _is_extension_url(details.get("url")) or _stack_has_extension(details.get("stackTrace")):
                return
            text = (details.get("exception") or {}).get("description") or details.get("text") or "Uncaught exception"
            with self.lock:
                self.page_errors.append(str(text).splitlines()[0][:240])
        elif method == "Runtime.consoleAPICalled":
            if params.get("type") != "error":
                return
            if _stack_has_extension(params.get("stackTrace")):
                return
            parts = []
            for arg in params.get("args") or []:
                if "value" in arg:
                    parts.append(str(arg["value"]))
                elif "description" in arg:
                    parts.append(str(arg["description"]))
            msg = " ".join(parts) or "console.error"
            with self.lock:
                self.console_errors.append(msg.splitlines()[0][:240])
        elif method == "Network.responseReceived":
            resp = params.get("response") or {}
            url = str(resp.get("url") or "")
            if _is_extension_url(url):
                return
            status = int(resp.get("status") or 0)
            if status >= 400:
                with self.lock:
                    self.http_errors.append(f"HTTP {status} {url}")


class SmokeHTTPHandler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".js": "text/javascript; charset=utf-8",
        ".mjs": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".html": "text/html; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".json": "application/json",
        ".webmanifest": "application/manifest+json",
    }

    status_state: dict[str, Any] = MOCK_STATUS
    mode_requests: list[tuple[str, dict[str, Any]]] = []
    offer_requests: list[dict[str, Any]] = []
    stream_requests: list[tuple[str, dict[str, Any]]] = []
    win_modes: list[dict[str, int]] = []
    race_hooks: dict[str, Any] = {}

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _send_json(self, payload: dict[str, Any] | list[Any], status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if path == "/api/status":
            body = json.dumps(self.status_state).encode("utf-8")
            gate = self.race_hooks.get("stale_status_gate")
            if gate is not None and not gate.is_set():
                with self.race_hooks["lock"]:
                    self.race_hooks["stale_held"] += 1
                gate.wait(timeout=5.0)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                with self.race_hooks["lock"]:
                    self.race_hooks["stale_sent"] += 1
                return
            self._send_json(self.status_state)
            return
        if path == "/api/config":
            self._send_json({})
            return
        if path.startswith("/api/displays/") and path.endswith("/modes"):
            self._send_json(self.win_modes)
            return
        if path.startswith("/api/sessions/") and path.endswith("/stats"):
            self._send_json({})
            return
        if path == "/presentation-watchdog.js":
            src = Path(__file__).resolve().parents[3] / "web" / "presentation-watchdog.js"
            body = src.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/javascript; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if path.startswith("/display/"):
            self.path = "/index.html"
        super().do_GET()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        body: dict[str, Any] = {}
        if raw:
            try:
                body = json.loads(raw.decode("utf-8"))
            except ValueError:
                body = {}
        path = urllib.parse.urlsplit(self.path).path
        if path == "/api/offer":
            self.offer_requests.append(body)
            self._send_json({"sessionID": "smoke-1", "sdp": ""})
            return
        if path.startswith("/api/sessions/") and path.endswith("/stream"):
            self.stream_requests.append((path, body))
            stream_gate = self.race_hooks.get("stream_post_gate")
            if stream_gate is not None and not stream_gate.is_set():
                self.race_hooks["stream_post_seen"].set()
                stream_gate.wait(timeout=5.0)
            if self.race_hooks.get("fail_stream_once"):
                self.race_hooks["fail_stream_once"] = False
                self._send_json({"error": "temporary"}, status=500)
                return
            self._send_json({"ok": True, "maxSizeApplied": True})
            return
        if path.startswith("/api/sessions/") and path.endswith("/display"):
            display_gate = self.race_hooks.get("display_post_gate")
            if display_gate is not None and not display_gate.is_set():
                self.race_hooks["display_post_seen"].set()
                display_gate.wait(timeout=5.0)
            self._send_json({"ok": True})
            return
        if path.startswith("/api/displays/") and path.endswith("/mode"):
            post_gate = self.race_hooks.get("mode_post_gate")
            if post_gate is not None and not post_gate.is_set():
                self.race_hooks["mode_post_seen"].set()
                post_gate.wait(timeout=5.0)
            self.mode_requests.append((path, body))
            disp_id = urllib.parse.unquote(path[len("/api/displays/"):-len("/mode")])
            for disp in self.status_state.get("displays") or []:
                if disp.get("id") == disp_id:
                    w = int(body.get("width") or disp["width"])
                    h = int(body.get("height") or disp["height"])
                    if self.status_state.get("platform") == "windows":
                        disp["width"] = w
                        disp["height"] = h
                        disp["pixelWidth"] = w
                        disp["pixelHeight"] = h
                    else:
                        scale = 2 if body.get("hiDPI") else 1
                        disp["width"] = w
                        disp["height"] = h
                        disp["pixelWidth"] = w * scale
                        disp["pixelHeight"] = h * scale
                    payload = dict(disp)
                    if self.race_hooks.get("mode_reconnect_required"):
                        payload["reconnectRequired"] = True
                    self._send_json(payload)
                    return
        self._send_json({"ok": True})

    def do_DELETE(self) -> None:
        self._send_json({"ok": True})


@contextmanager
def _keyboard_session(
    cdp: CDPClient, origin: str, status_state: dict[str, Any], wait_until: Any, platform_name: str,
) -> Iterator[str]:
    """Record the viewer's binary input frames in an isolated browser tab."""
    target_id, session_id = open_cdp_target(cdp)
    previous = status_state["platform"], status_state["displays"]
    status_state["platform"] = platform_name
    status_state["displays"] = [
        {
            "id": "keyboard-1",
            "name": "Keyboard Display",
            "width": 1920,
            "height": 1080,
            "pixelWidth": 1920,
            "pixelHeight": 1080,
            "primary": True,
            "isVirtual": False,
        }
    ]
    recorder = """(() => {
          // The smoke server returns an empty SDP; keep the input session alive.
          RTCPeerConnection.prototype.setRemoteDescription = async () => {};
          const createChannel = RTCPeerConnection.prototype.createDataChannel;
          window.__keyFrames = [];
          const dec = new TextDecoder();
          RTCPeerConnection.prototype.createDataChannel = function (label, opts) {
            if (label === 'input') {
              window.__inputOpen = true;
              return {
                label,
                readyState: 'open',
                bufferedAmount: 0,
                bufferedAmountLowThreshold: 0,
                addEventListener() {},
                removeEventListener() {},
                close() {},
                send(data) {
                  const u8 = data instanceof Uint8Array
                    ? data
                    : ArrayBuffer.isView(data)
                      ? new Uint8Array(data.buffer, data.byteOffset, data.byteLength)
                      : data instanceof ArrayBuffer
                        ? new Uint8Array(data)
                        : null;
                  if (u8 && u8.length >= 4 && (u8[0] === 5 || u8[0] === 6)) {
                    const n = u8[3];
                    window.__keyFrames.push({
                      op: u8[0],
                      mods: u8[1],
                      repeat: u8[2],
                      code: dec.decode(u8.subarray(4, 4 + n)),
                    });
                  }
                },
              };
            }
            return createChannel.call(this, label, opts);
          };
        })()"""
    try:
        cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": recorder}, session_id=session_id)
        cdp.call("Page.navigate", {"url": origin + "/display/keyboard-1"}, session_id=session_id)
        wait_until(lambda: cdp.evaluate("window.__inputOpen === true", session_id), "Keyboard channel did not open")
        yield session_id
    finally:
        status_state["platform"], status_state["displays"] = previous
        close_cdp_target(cdp, target_id, session_id)


def run_swap_ctrl_cmd_check(cdp: CDPClient, session_id: str, status_state: dict[str, Any], wait_until: Any) -> None:
    """Verify cross-OS Swap Ctrl / Cmd swaps ControlLeft and MetaLeft on the wire."""
    is_mac = cdp.evaluate("/Mac/i.test(navigator.platform || navigator.userAgent || '')", session_id)
    origin = cdp.evaluate("location.origin", session_id)
    with _keyboard_session(cdp, origin, status_state, wait_until, "windows" if is_mac else "macos") as session_id:
        res = cdp.evaluate(
            """(() => {
              const stage = document.getElementById('stage');
              const firePair = () => {
                window.__keyFrames.length = 0;
                stage.focus();
                stage.dispatchEvent(new KeyboardEvent('keydown', { code: 'ControlLeft', key: 'Control', ctrlKey: true, cancelable: true, bubbles: true }));
                stage.dispatchEvent(new KeyboardEvent('keyup', { code: 'ControlLeft', key: 'Control', ctrlKey: false, cancelable: true, bubbles: true }));
                stage.dispatchEvent(new KeyboardEvent('keydown', { code: 'MetaLeft', key: 'Meta', metaKey: true, cancelable: true, bubbles: true }));
                stage.dispatchEvent(new KeyboardEvent('keyup', { code: 'MetaLeft', key: 'Meta', metaKey: false, cancelable: true, bubbles: true }));
                return window.__keyFrames.slice();
              };
              const findSwapButtons = () => {
                document.getElementById('qualityButton').click();
                const details = document.querySelector('#panel details');
                if (details) details.open = true;
                for (const field of document.querySelectorAll('#panel .field')) {
                  if (field.textContent.includes('Swap Ctrl / Cmd')) {
                    const find = name => [...field.querySelectorAll('button')].find(b => b.textContent === name);
                    return { off: find('Off'), on: find('On') };
                  }
                }
                return { off: null, on: null };
              };
              const before = firePair();
              const { off, on } = findSwapButtons();
              if (!off || !on) return { error: 'Swap Ctrl / Cmd segmented control not found' };
              const initialOff = off.getAttribute('aria-pressed');
              on.click();
              const onPressed = on.getAttribute('aria-pressed');
              const storedOn = localStorage.getItem('tailremote.swapCtrlCmd');
              document.getElementById('panel').close();
              const swapped = firePair();
              const again = findSwapButtons();
              again.off.click();
              const offPressed = again.off.getAttribute('aria-pressed');
              const storedOff = localStorage.getItem('tailremote.swapCtrlCmd');
              document.getElementById('panel').close();
              return { before, swapped, initialOff, onPressed, storedOn, offPressed, storedOff };
            })()""",
            session_id,
        )
        expected_before = [
            {"op": 5, "mods": 2, "repeat": 0, "code": "ControlLeft"},
            {"op": 6, "mods": 0, "repeat": 0, "code": "ControlLeft"},
            {"op": 5, "mods": 8, "repeat": 0, "code": "MetaLeft"},
            {"op": 6, "mods": 0, "repeat": 0, "code": "MetaLeft"},
        ]
        expected_swapped = [
            {"op": 5, "mods": 8, "repeat": 0, "code": "MetaLeft"},
            {"op": 6, "mods": 0, "repeat": 0, "code": "MetaLeft"},
            {"op": 5, "mods": 2, "repeat": 0, "code": "ControlLeft"},
            {"op": 6, "mods": 0, "repeat": 0, "code": "ControlLeft"},
        ]
        if (
            res.get("error")
            or res.get("before") != expected_before
            or res.get("swapped") != expected_swapped
            or res.get("initialOff") != "true"
            or res.get("onPressed") != "true"
            or res.get("storedOn") != "1"
            or res.get("offPressed") != "true"
            or res.get("storedOff") != "0"
        ):
            raise RuntimeError(f"Cross-OS Swap Ctrl / Cmd E2E check failed: {res!r}")


def run_mac_keyboard_check(cdp: CDPClient, session_id: str, status_state: dict[str, Any], wait_until: Any) -> None:
    origin = cdp.evaluate("location.origin", session_id)
    with _keyboard_session(cdp, origin, status_state, wait_until, "macos") as sid:
        try:
            _check_mac_shortcuts(cdp, sid)
            _check_keyboard_reload(cdp, sid, wait_until)
        finally:
            cdp.evaluate("localStorage.removeItem('tailremote.captureModifier')", sid)


def _check_mac_shortcuts(cdp: CDPClient, session_id: str) -> None:
    cdp.evaluate(
        """(() => {
          const stage = document.getElementById('stage');
          const keyboard = document.getElementById('keyboardButton');
          const panel = document.getElementById('panel');
          const open = () => {
            if (keyboard.hidden) throw Error('Missing Mac keyboard menu');
            keyboard.click();
          };
          const choose = name => {
            const button = [...panel.querySelectorAll('button')].find(b => b.textContent.startsWith(name));
            if (!button) throw Error(`Missing keyboard action ${name}`);
            button.click();
          };
          const frames = window.__keyFrames;
          frames.length = 0;
          const fire = (code, down, altKey = true) => stage.dispatchEvent(new KeyboardEvent(
            down ? 'keydown' : 'keyup', {code, altKey, cancelable: true, bubbles: true}
          ));
          const tap = code => { fire(code, true); fire(code, false); };
          const expect = (...wanted) => {
            const actual = frames.splice(0).map(f => `${f.op === 5 ? '+' : '-'}${f.code}:${f.mods}`);
            if (actual.join() !== wanted.join()) throw Error(`Expected ${wanted}; received ${actual}`);
          };
          const chord = (mod, bit, code) => expect(`+${mod}:${bit}`, `+${code}:${bit}`, `-${code}:${bit}`, `-${mod}:0`);
          open();
          choose('App Exposé');
          chord('ControlLeft', 2, 'ArrowDown');
          open();
          choose('On');
          stage.focus();
          fire('AltRight', true);
          tap('Tab');
          fire('ShiftLeft', true);
          tap('Tab');
          fire('ShiftLeft', false);
          fire('AltRight', false, false);
          expect('+MetaLeft:8', '+Tab:8', '-Tab:8', '+ShiftLeft:9', '+Tab:9', '-Tab:9', '-ShiftLeft:8', '-MetaLeft:0');
          for (const code of ['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'Space', 'KeyQ', 'KeyW']) {
            fire('AltRight', true);
            tap(code);
            fire('AltRight', false, false);
            if (code.startsWith('Arrow')) chord('ControlLeft', 2, code);
            else chord('MetaLeft', 8, code);
          }
          fire('AltRight', true);
          tap('Tab');
          stage.blur();
          chord('MetaLeft', 8, 'Tab');
          open();
          choose('Left');
          panel.close();
          stage.focus();
          fire('AltLeft', true);
          tap('Tab');
          fire('AltLeft', false, false);
          chord('MetaLeft', 8, 'Tab');
          fire('Escape', true, false);
          fire('Escape', false, false);
          expect('+Escape:0', '-Escape:0');
        })()""",
        session_id,
    )


def _check_keyboard_reload(cdp: CDPClient, session_id: str, wait_until: Any) -> None:
    # Simulate fullscreen before /api/status resolves and a denied lock on opt-in.
    cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": """
      window.lockRequests = 0;
      Object.defineProperty(navigator, 'keyboard', {value: {
        async lock() { window.lockRequests++; throw new DOMException('denied', 'NotAllowedError'); },
        unlock() {},
      }});
      const originalFetch = window.fetch;
      window.fetch = function(url, ...args) {
        if (url === '/api/status') {
          window.fetch = originalFetch;
          // The page prefetches status in <head>, before app.js installs its listeners.
          return new Promise(resolve => document.addEventListener('DOMContentLoaded', () => {
            Object.defineProperty(document, 'fullscreenElement', {get: () => document.getElementById('viewer')});
            document.dispatchEvent(new Event('fullscreenchange'));
            resolve(originalFetch.call(this, url, ...args));
          }, {once: true}));
        }
        return originalFetch.call(this, url, ...args);
      };
    """}, session_id=session_id)
    cdp.call("Page.reload", {}, session_id=session_id)
    wait_until(lambda: cdp.evaluate("window.lockRequests !== undefined && window.__inputOpen", session_id),
               "Mac viewer did not reload")
    cdp.evaluate(
        """(async () => {
          const keyboard = document.getElementById('keyboardButton');
          const panel = document.getElementById('panel');
          keyboard.click();
          const selected = [...panel.querySelectorAll('button[aria-pressed=true]')].map(b => b.textContent);
          if (!selected.includes('Off') || !selected.some(text => text.startsWith('Left'))) {
            throw Error(`Expected remembered Left Option with capture off, got ${selected}`);
          }
          if (!document.fullscreenElement || window.lockRequests) throw Error('Unexpected startup lock');
          [...panel.querySelectorAll('button')].find(b => b.textContent === 'On').click();
          await Promise.resolve();
          keyboard.click();
          if (window.lockRequests !== 1 || !panel.textContent.includes('Browser lock failed')) {
            throw Error('Denied keyboard lock was not reported');
          }
          panel.close();
          const stage = document.getElementById('stage');
          stage.focus();
          for (const [type, code] of [['keydown', 'AltLeft'], ['keydown', 'Tab'], ['keyup', 'Tab'], ['keyup', 'AltLeft']]) {
            stage.dispatchEvent(new KeyboardEvent(type, {code, altKey: code !== 'AltLeft' || type === 'keydown',
              bubbles: true, cancelable: true}));
          }
          if (!window.__keyFrames.some(f => f.op === 5 && f.code === 'Tab' && f.mods === 8)) {
            throw Error('Remembered modifier failed after lock denial');
          }
        })()""", session_id,
    )


def run_presentation_watchdog_check(cdp: CDPClient, session_id: str) -> None:
    res = cdp.evaluate(
        """(async () => {
          const { createPresentationWatchdog } = await import('/presentation-watchdog.js');
          const canvas = document.createElement('canvas');
          canvas.width = 64;
          canvas.height = 64;
          const ctx = canvas.getContext('2d');
          let tick = 0;
          let drawing = true;
          const draw = () => {
            if (!drawing) return;
            ctx.fillStyle = tick % 2 === 0 ? '#1188ff' : '#ff6622';
            ctx.fillRect(0, 0, 64, 64);
            tick++;
          };
          draw();
          const drawTimer = setInterval(draw, 33);
          const stream = canvas.captureStream(30);
          const video = document.createElement('video');
          video.muted = true;
          video.playsInline = true;
          video.style.cssText = 'position:fixed;width:64px;height:64px;opacity:0.01;pointer-events:none';
          document.body.appendChild(video);

          const waitFor = async (pred, timeoutMs = 3000) => {
            const deadline = performance.now() + timeoutMs;
            while (performance.now() < deadline) {
              if (pred()) return true;
              await new Promise((r) => setTimeout(r, 25));
            }
            return pred();
          };

          let watchdog = null;
          let onPause = null;
          let onPlaying = null;
          try {
            if (typeof video.requestVideoFrameCallback !== 'function') {
              return { error: 'requestVideoFrameCallback missing' };
            }
            video.srcObject = stream;
            await video.play();

            let active = true;
            let decoded = 0;
            let resumeCalls = 0;
            let keyframeCalls = 0;
            let reconnectCalls = 0;
            let srcClearedObserved = false;
            let blockRvfc = false;

            const origRvfc = video.requestVideoFrameCallback.bind(video);
            video.requestVideoFrameCallback = (cb) => origRvfc((...args) => {
              if (!blockRvfc) cb(...args);
            });

            const origSrcDesc = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'srcObject');
            Object.defineProperty(video, 'srcObject', {
              configurable: true,
              get() { return origSrcDesc.get.call(this); },
              set(v) {
                if (v === null) srcClearedObserved = true;
                origSrcDesc.set.call(this, v);
              },
            });

            watchdog = createPresentationWatchdog({
              video,
              isSessionActive: () => active,
              readDiag: async () => {
                decoded += 15;
                return { framesDecoded: decoded };
              },
              onResumeVideo: () => {
                resumeCalls++;
                video.play().catch(() => {});
              },
              onRequestKeyframe: () => { keyframeCalls++; },
              onReconnect: () => { reconnectCalls++; },
              checkIntervalMs: 180,
            });
            onPause = () => watchdog.onPause();
            onPlaying = () => watchdog.onPlaying();
            video.addEventListener('pause', onPause);
            video.addEventListener('playing', onPlaying);

            watchdog.start();
            // 1) Healthy playback with live canvas frames must not trigger recovery
            await new Promise((r) => setTimeout(r, 420));
            const healthyNoTrigger = keyframeCalls === 0 && resumeCalls === 0 && reconnectCalls === 0;

            // 2) Stalled presentation triggers Stage 1 rebind; resuming frames recovers rVFC without Stage 2
            drawing = false;
            const stage1Ok = await waitFor(() => keyframeCalls >= 1 && resumeCalls >= 1 && video.srcObject === stream, 3000);
            drawing = true;
            await waitFor(() => !video.paused && video.srcObject === stream, 1500);
            await new Promise((r) => setTimeout(r, 420));
            const recoveredNoEscalation = reconnectCalls === 0 && video.srcObject === stream && !video.paused;

            // 3) Blocked rVFC escalates from Stage 1 to a single Stage 2 reconnect
            keyframeCalls = 0;
            resumeCalls = 0;
            reconnectCalls = 0;
            blockRvfc = true;
            const stage1Persistent = await waitFor(() => keyframeCalls >= 1 && resumeCalls >= 1 && video.srcObject === stream, 3000);
            const stage2Ok = await waitFor(() => reconnectCalls === 1, 3000);
            await new Promise((r) => setTimeout(r, 420));
            const boundedReconnect = reconnectCalls === 1;

            return {
              healthyNoTrigger,
              srcClearedObserved,
              stage1Ok,
              recoveredNoEscalation,
              stage1Persistent,
              stage2Ok,
              boundedReconnect,
            };
          } finally {
            watchdog?.stop();
            if (onPause) video.removeEventListener('pause', onPause);
            if (onPlaying) video.removeEventListener('playing', onPlaying);
            delete video.requestVideoFrameCallback;
            delete video.srcObject;
            clearInterval(drawTimer);
            video.srcObject = null;
            video.remove();
            for (const track of stream.getTracks()) track.stop();
          }
        })()""",
        session_id,
    )
    if (
        not isinstance(res, dict)
        or res.get("error")
        or not res.get("healthyNoTrigger")
        or not res.get("srcClearedObserved")
        or not res.get("stage1Ok")
        or not res.get("recoveredNoEscalation")
        or not res.get("stage1Persistent")
        or not res.get("stage2Ok")
        or not res.get("boundedReconnect")
    ):
        raise RuntimeError(f"Real-browser presentation watchdog check failed: {res!r}")

