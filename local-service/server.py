"""Local VieNeu-TTS speech server that shuts itself down when idle.

Wraps the FastAPI ``app`` from ``apps/openai_speech.py`` (unchanged) and serves
it on 127.0.0.1:8765 only. The process exits after ``VIENEU_IDLE_MINUTES``
(default 60, decimals allowed) with no ``POST /v1/audio/speech`` request,
which frees the GPU memory.

* An ASGI middleware counts speech requests in flight until the response has
  fully ended (stream finished, failed or client gone). The server never stops
  while that count is above zero.
* The idle clock starts when the server is ready (model loaded and warmed up)
  and restarts each time the last speech request ends. ``/health`` and the
  other routes do not touch it.
* Shutdown is graceful: uvicorn's ``should_exit`` is set.
* ``POST /local/shutdown`` (with header ``X-VieNeu-Local: 1``) asks for the
  same graceful shutdown once no speech request is running.
* Voices saved with ``tts.py --add-voice`` (ROOT\\voices\\voices.json) are
  enrolled again at every start, before the port opens; ``DELETE
  /local/voices/{name}`` (same header) removes one from the running server.

Logs go to ROOT\\logs\\server.log. Usually started by tts.py; to run by hand:

    ROOT\\repo\\.venv\\Scripts\\python.exe ROOT\\repo\\local-service\\server.py
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common as C  # noqa: E402

sys.path.insert(1, str(C.REPO))   # so `apps` imports from this checkout

# Caches and temp files must land on ROOT before huggingface_hub/torch import.
C.apply_service_env()

LOG_FILE = C.LOG_DIR / "server.log"


def _setup_logging() -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(fh)
    if sys.stderr is not None:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root.addHandler(sh)


_setup_logging()   # before importing the app, so its logging.basicConfig is a no-op
log = logging.getLogger("vieneu.local")

SPEECH_PATH = "/v1/audio/speech"
SHUTDOWN_PATH = "/local/shutdown"


class IdleTracker:
    """Pure ASGI middleware: counts speech requests until their response ends."""

    def __init__(self, app):
        self.app = app
        self._lock = threading.Lock()
        self.active = 0
        self.last_activity = time.monotonic()
        self.shutdown_requested = False

    def touch(self) -> None:
        with self._lock:
            self.last_activity = time.monotonic()

    def snapshot(self) -> tuple[int, float]:
        with self._lock:
            return self.active, self.last_activity

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path, method = scope.get("path", ""), scope.get("method", "")
        if path == SHUTDOWN_PATH:
            return await self._shutdown(scope, receive, send)
        if not (path == SPEECH_PATH and method == "POST"):
            return await self.app(scope, receive, send)
        with self._lock:
            self.active += 1
        try:
            # Returns only once the (streaming) response is over: completed,
            # raised, or cancelled because the client disconnected.
            await self.app(scope, receive, send)
        finally:
            with self._lock:
                self.active -= 1
                self.last_activity = time.monotonic()

    async def _shutdown(self, scope, receive, send):
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        ok = scope.get("method") == "POST" and headers.get(C.SHUTDOWN_HEADER.lower()) == "1"
        status, body = (202, b'{"status":"shutting down"}') if ok else (403, b'{"error":"forbidden"}')
        if ok:
            log.info("shutdown requested via %s", SHUTDOWN_PATH)
            self.shutdown_requested = True
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})


def _watchdog(server, tracker: IdleTracker, idle_s: float) -> None:
    while not server.started:
        if server.should_exit:
            return
        time.sleep(0.2)
    tracker.touch()   # idle clock starts when the server is ready
    log.info("ready on %s; idle timeout %.2f min", C.BASE_URL, idle_s / 60)
    step = min(5.0, max(0.5, idle_s / 10))
    while not server.should_exit:
        time.sleep(step)
        active, last = tracker.snapshot()
        if active:
            continue
        idle_for = time.monotonic() - last
        if tracker.shutdown_requested or idle_for >= idle_s:
            reason = "shutdown requested" if tracker.shutdown_requested else f"idle for {idle_for/60:.2f} min"
            log.info("%s, no request running: shutting down", reason)
            server.should_exit = True
            return


def _install_custom_voices(app, speech) -> None:
    """Saved voices (ROOT\\voices\\voices.json) come back on every start, and
    DELETE /local/voices/{name} drops one from the running server.

    Added to the app object at runtime; apps/openai_speech.py is unchanged.
    The startup hook runs after the app's own (which loads the engine), and
    uvicorn opens the port only once both are done.
    """
    from fastapi import Header, HTTPException

    def enroll_saved() -> None:
        eng = speech.engine()
        for name, v in C.load_voices().items():
            clip = C.VOICES_DIR / v.get("file", "")
            if name in eng.builtin_voices:
                log.warning("saved voice %r has a built-in name; skipped", name)
                continue
            if not clip.is_file():
                log.warning("saved voice %r: clip %s missing; skipped", name, clip)
                continue
            try:
                t = time.perf_counter()
                eng.tts.add_voice(name, str(clip), denoise=bool(v.get("denoise", True)),
                                  description=v.get("description", ""))
                log.info("enrolled saved voice %r in %.2fs", name, time.perf_counter() - t)
            except Exception:   # noqa: BLE001 — one bad clip must not stop the server
                log.exception("could not enroll saved voice %r", name)

    app.router.on_startup.append(enroll_saved)

    def delete_voice(name: str, x_vieneu_local: str | None = Header(default=None)):
        if x_vieneu_local != "1":
            raise HTTPException(403, "forbidden")
        eng = speech.engine()
        if name in eng.builtin_voices:
            raise HTTPException(409, f"'{name}' is a built-in voice")
        if name not in eng.tts._preset_voices:
            raise HTTPException(404, f"no voice '{name}'")
        eng.tts.remove_voice(name)
        log.info("removed voice %r", name)
        return {"id": name, "deleted": True}

    app.add_api_route("/local/voices/{name}", delete_voice, methods=["DELETE"])


def _port_free() -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((C.HOST, C.PORT))
            return True
        except OSError:
            return False


def main() -> int:
    if not _port_free():
        log.error("port %d on %s is already in use; not starting a second server", C.PORT, C.HOST)
        return 2
    pid = os.getpid()
    C.PID_FILE.write_text(str(pid), encoding="ascii")
    log.info("starting (pid %d, root %s)", pid, C.ROOT)
    try:
        import uvicorn
        from apps import openai_speech as speech   # engine loads in the app's startup event
        app = speech.app
        _install_custom_voices(app, speech)

        tracker = IdleTracker(app)
        config = uvicorn.Config(tracker, host=C.HOST, port=C.PORT, workers=1,
                                log_config=None, log_level="info", lifespan="on")
        server = uvicorn.Server(config)
        idle_s = C.idle_minutes() * 60
        threading.Thread(target=_watchdog, args=(server, tracker, idle_s), daemon=True,
                         name="idle-watchdog").start()
        server.run()
        if not server.started:
            log.error("server did not start (see errors above)")
            return 1
        log.info("stopped")
        return 0
    except Exception:
        log.exception("server crashed")
        return 1
    finally:
        if C.read_pid() == pid:
            try:
                C.PID_FILE.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
