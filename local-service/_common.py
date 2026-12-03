"""Shared paths and settings for the local VieNeu-TTS service (stdlib only).

Layout (ROOT defaults to the folder that contains ``repo``)::

    ROOT\\repo\\local-service\\   this code
    ROOT\\uv\\  ROOT\\hf\\  ROOT\\tmp\\  ROOT\\output\\  ROOT\\logs\\

Override ROOT with the VIENEU_ROOT environment variable.
"""
from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
ROOT = Path(os.environ.get("VIENEU_ROOT") or REPO.parent).resolve()

HOST = "127.0.0.1"
PORT = 8765
BASE_URL = f"http://{HOST}:{PORT}"
MAX_INPUT_CHARS = 20_000          # SpeechRequest.input max_length in apps/openai_speech.py
DEFAULT_IDLE_MINUTES = 60.0

LOG_DIR = ROOT / "logs"
TMP_DIR = ROOT / "tmp"
OUTPUT_DIR = ROOT / "output"
VOICES_DIR = ROOT / "voices"          # your own voices: clips + voices.json (never in the repo)
VOICES_MANIFEST = VOICES_DIR / "voices.json"
PID_FILE = TMP_DIR / "server.pid"
START_LOCK = TMP_DIR / "server-start.lock"

# The only header that lets a caller stop the server through /local/shutdown.
# A browser cannot send a custom header cross-origin without a CORS preflight,
# which this server never approves.
SHUTDOWN_HEADER = "X-VieNeu-Local"


def service_env(base: dict | None = None) -> dict:
    """Environment for the server process: every cache and temp dir on ROOT.

    Applied only to our own processes; the user/system environment is untouched.
    """
    env = dict(os.environ if base is None else base)
    env.update({
        "UV_CACHE_DIR": str(ROOT / "uv" / "cache"),
        "UV_PYTHON_INSTALL_DIR": str(ROOT / "uv" / "python"),
        "HF_HOME": str(ROOT / "hf"),
        "TEMP": str(TMP_DIR),
        "TMP": str(TMP_DIR),
        "VIENEU_ROOT": str(ROOT),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    })
    return env


def apply_service_env() -> None:
    """Put the service environment into *this* process (before heavy imports)."""
    os.environ.update(service_env())
    for d in (LOG_DIR, TMP_DIR, OUTPUT_DIR, ROOT / "hf"):
        d.mkdir(parents=True, exist_ok=True)


def idle_minutes() -> float:
    raw = os.environ.get("VIENEU_IDLE_MINUTES", "")
    try:
        v = float(raw) if raw.strip() else DEFAULT_IDLE_MINUTES
    except ValueError:
        v = DEFAULT_IDLE_MINUTES
    return v if v > 0 else DEFAULT_IDLE_MINUTES


def load_voices() -> dict:
    """Saved custom voices: {name: {"file": ..., "description": ..., "denoise": bool}}."""
    import json
    try:
        data = json.loads(VOICES_MANIFEST.read_text(encoding="utf-8"))
        return dict(data.get("voices") or {})
    except (OSError, ValueError):
        return {}


def save_voices(voices: dict) -> None:
    import json
    VOICES_DIR.mkdir(parents=True, exist_ok=True)
    tmp = VOICES_MANIFEST.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"voices": voices}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, VOICES_MANIFEST)


def venv_python() -> Path:
    if sys.platform == "win32":
        return REPO / ".venv" / "Scripts" / "python.exe"
    return REPO / ".venv" / "bin" / "python"


# ── process helpers (Windows-safe: never os.kill(pid, 0), which terminates) ──

def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    k32 = ctypes.windll.kernel32
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return False
    try:
        code = ctypes.c_ulong()
        if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


def read_pid() -> int | None:
    try:
        return int(PID_FILE.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


def _image_path(pid: int) -> str | None:
    if sys.platform != "win32":
        return None
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, pid)
    if not h:
        return None
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = ctypes.c_ulong(len(buf))
        if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return None
        return buf.value
    finally:
        k32.CloseHandle(h)


def server_pid_alive() -> int | None:
    """PID from the pid file if that process is still a Python under ROOT
    (a stale file whose PID was reused by another program does not count).
    On Windows the venv's python.exe is a launcher that runs the interpreter
    from ROOT\\uv\\python as a child, so the server's own PID is that child."""
    pid = read_pid()
    if pid is None or not pid_alive(pid):
        return None
    img = _image_path(pid)
    if img is not None:
        p = Path(img)
        homes = [str(ROOT).lower()] + [h.lower() for h in _venv_homes()]
        if not (p.name.lower().startswith("python") and any(str(p).lower().startswith(h) for h in homes)):
            return None
    return pid


def _venv_homes() -> list[str]:
    """Folder of the base interpreter the venv was made from (pyvenv.cfg ``home``):
    uv may reuse a Python already installed on the machine."""
    try:
        for line in (REPO / ".venv" / "pyvenv.cfg").read_text(encoding="utf-8").splitlines():
            k, _, v = line.partition("=")
            if k.strip().lower() == "home" and v.strip():
                return [str(Path(v.strip()).resolve())]
    except OSError:
        pass
    return []
