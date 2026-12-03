"""Text to speech through the local VieNeu-TTS server (starts it when needed).

    python tts.py --text "Xin chào" --out hello.wav [--voice NAME]
    python tts.py --text-file input.txt --out speech.wav
    python tts.py --list-voices
    python tts.py --status | --stop

Prints the absolute path of the WAV file on stdout (progress goes to stderr).
Standard library only. Exit codes: 0 ok, 2 bad input, 1 any other error.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common as C  # noqa: E402

START_TIMEOUT_S = 15 * 60     # first start downloads the model
MAX_429_RETRIES = 60
REQUEST_TIMEOUT_S = 600       # max silence between two chunks of the stream


class UserError(Exception):
    """Bad input; exit code 2."""


def err(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# ── server lifecycle ─────────────────────────────────────────────────────────

def health(timeout: float = 2.0) -> dict | None:
    try:
        with urllib.request.urlopen(f"{C.BASE_URL}/health", timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:   # e.g. 503: running but the engine is down
        try:
            return json.loads(e.read().decode("utf-8"))
        except (OSError, ValueError):
            return {"status": "error", "http_status": e.code}
    except (OSError, ValueError, urllib.error.URLError):
        return None


class _StartLock:
    """Cross-process lock (a byte-range lock on a file) so that two callers
    never start two servers."""

    def __init__(self, path: Path, timeout: float):
        self.path, self.timeout, self.f = path, timeout, None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(self.path, "a+b")
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    self.f.seek(0)
                    msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.monotonic() > deadline:
                    self.f.close()
                    raise RuntimeError(f"timed out waiting for the start lock {self.path}")
                time.sleep(0.5)

    def __exit__(self, *exc):
        try:
            if sys.platform == "win32":
                import msvcrt
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.f.fileno(), fcntl.LOCK_UN)
        finally:
            self.f.close()


def _spawn_server() -> subprocess.Popen:
    py = C.venv_python()
    if not py.exists():
        raise RuntimeError(f"{py} not found; run install.ps1 first")
    C.LOG_DIR.mkdir(parents=True, exist_ok=True)
    out = open(C.LOG_DIR / "server.stdout.log", "ab")
    kw: dict = dict(cwd=str(C.REPO), env=C.service_env(), stdin=subprocess.DEVNULL,
                    stdout=out, stderr=subprocess.STDOUT, close_fds=True)
    script = str(C.HERE / "server.py")
    if sys.platform == "win32":
        flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                 | subprocess.CREATE_NO_WINDOW)
        try:
            # Leave the caller's job object, so the server outlives this command.
            return subprocess.Popen([str(py), script], creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kw)
        except OSError:
            return subprocess.Popen([str(py), script], creationflags=flags, **kw)
        finally:
            out.close()
    try:
        return subprocess.Popen([str(py), script], start_new_session=True, **kw)
    finally:
        out.close()


def _wait_ready(proc: subprocess.Popen | None, pid: int | None, t0: float) -> dict:
    last_note = 0.0
    while time.monotonic() - t0 < START_TIMEOUT_S:
        h = health()
        if h is not None and h.get("status") == "ok":
            return h
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"server exited with code {proc.returncode} while starting; "
                               f"see {C.LOG_DIR / 'server.log'}")
        if proc is None and pid is not None and not C.pid_alive(pid):
            raise RuntimeError(f"server (pid {pid}) exited while starting; see {C.LOG_DIR / 'server.log'}")
        if time.monotonic() - last_note > 30:
            err(f"... waiting for the TTS server ({time.monotonic() - t0:.0f}s; "
                "loading the model; the very first start also downloads it)")
            last_note = time.monotonic()
        time.sleep(1.0)
    raise RuntimeError(f"server not ready after {START_TIMEOUT_S}s; see {C.LOG_DIR / 'server.log'}")


def ensure_server() -> dict:
    h = health()
    if h is not None and h.get("status") == "ok":
        return h
    t0 = time.monotonic()
    with _StartLock(C.START_LOCK, START_TIMEOUT_S + 60):
        h = health()
        if h is not None and h.get("status") == "ok":
            return h
        if h is not None:   # up but broken (e.g. 503 from a dead scheduler)
            raise RuntimeError(f"server is unhealthy: {h}; stop it with --stop and retry")
        pid = C.server_pid_alive()
        if pid is not None:
            err(f"TTS server (pid {pid}) is starting; waiting...")
            return _wait_ready(None, pid, t0)
        err("starting the TTS server in the background...")
        proc = _spawn_server()
        h = _wait_ready(proc, None, t0)
        err(f"TTS server ready in {time.monotonic() - t0:.1f}s (backend={h.get('backend')})")
        return h


def stop_server() -> int:
    if health() is None and C.server_pid_alive() is None:
        err("server is not running")
        return 0
    req = urllib.request.Request(f"{C.BASE_URL}/local/shutdown", method="POST",
                                 headers={C.SHUTDOWN_HEADER: "1"}, data=b"")
    try:
        urllib.request.urlopen(req, timeout=5).close()
    except (OSError, urllib.error.URLError) as e:
        err(f"could not reach the server: {e}")
        return 1
    err("shutdown requested; the server exits once no request is running")
    for _ in range(60):
        if health(timeout=1) is None and C.server_pid_alive() is None:
            err("server stopped")
            return 0
        time.sleep(1)
    err("server still running (a long request may be in progress)")
    return 1


# ── API calls ────────────────────────────────────────────────────────────────

def _conn() -> http.client.HTTPConnection:
    return http.client.HTTPConnection(C.HOST, C.PORT, timeout=REQUEST_TIMEOUT_S)


def list_voices() -> list:
    ensure_server()
    with urllib.request.urlopen(f"{C.BASE_URL}/v1/voices", timeout=30) as r:
        return json.loads(r.read().decode("utf-8")).get("data", [])


def _fix_wav_header(path: Path) -> None:
    """The server streams a WAV header with unknown (0xFFFFFFFF) sizes; write
    the real RIFF and data sizes so every player reads the file."""
    size = path.stat().st_size
    with open(path, "r+b") as f:
        head = f.read(4096)
        if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            raise RuntimeError("server did not return a WAV stream")
        pos = 12
        while pos + 8 <= len(head):
            cid, csize = head[pos:pos + 4], struct.unpack_from("<I", head, pos + 4)[0]
            if cid == b"data":
                data_len = size - (pos + 8)
                data_len -= data_len % 2
                f.seek(4)
                f.write(struct.pack("<I", pos + 8 + data_len - 8))
                f.seek(pos + 4)
                f.write(struct.pack("<I", data_len))
                f.truncate(pos + 8 + data_len)
                if data_len == 0:
                    raise RuntimeError("server returned no audio")
                return
            pos += 8 + csize + (csize & 1)
        raise RuntimeError("WAV stream has no data chunk")


def synthesize(text: str, out: Path, voice: str | None) -> None:
    body = {"input": text, "response_format": "wav"}
    if voice:
        body["voice"] = voice
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    part = out.with_name(out.name + ".part")
    restarted = False
    attempt = 0
    while True:
        ensure_server()
        conn = _conn()
        try:
            try:
                conn.request("POST", "/v1/audio/speech", body=payload,
                             headers={"Content-Type": "application/json; charset=utf-8"})
                r = conn.getresponse()
            except (ConnectionError, http.client.RemoteDisconnected) as e:
                # The server may have hit its idle timeout between /health and this call.
                if restarted:
                    raise RuntimeError(f"could not reach the TTS server: {e}")
                restarted = True
                err("server went away; starting it again...")
                time.sleep(2)
                continue
            if r.status == 429:
                attempt += 1
                wait = r.getheader("Retry-After") or "1"
                r.read()
                if attempt > MAX_429_RETRIES:
                    raise RuntimeError("server stayed busy (429) too long; try again later")
                try:
                    delay = max(0.5, float(wait))
                except ValueError:
                    delay = 1.0
                err(f"server busy (429); retrying in {delay:g}s ({attempt}/{MAX_429_RETRIES})")
                time.sleep(delay)
                continue
            if r.status != 200:
                raw = r.read().decode("utf-8", "replace")
                try:
                    msg = json.loads(raw)["error"]["message"]
                except (ValueError, KeyError, TypeError):
                    msg = raw
                if r.status == 400:
                    raise UserError(f"server rejected the request: {msg}")
                raise RuntimeError(f"server error {r.status}: {msg}")
            out.parent.mkdir(parents=True, exist_ok=True)
            try:
                with open(part, "wb") as f:
                    while True:
                        # IncompleteRead / ConnectionError if the stream breaks midway
                        chunk = r.read(65536)
                        if not chunk:
                            break
                        f.write(chunk)
                _fix_wav_header(part)
                os.replace(part, out)
            except BaseException:
                try:
                    part.unlink()
                except OSError:
                    pass
                raise
            return
        finally:
            conn.close()


# ── custom voices ────────────────────────────────────────────────────────────

# Same rule as apps/openai_speech.py (_VOICE_NAME).
_VOICE_NAME = re.compile(r"[^\W_][\w .\-]{0,63}")
_CLIP_EXTS = {".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac", ".mp4", ".wma", ".opus", ".webm"}
_MAX_CLIP_BYTES = 20 * 1024 * 1024

# Runs in the venv's Python (librosa + soundfile): decode any clip (m4a/mp3 via
# ffmpeg) to 16-bit mono WAV. The library reads references with soundfile,
# which cannot open m4a.
_CONVERT = r"""
import sys, warnings
warnings.filterwarnings("ignore")
import librosa, soundfile as sf
y, sr = librosa.load(sys.argv[1], sr=None, mono=True)
if len(y) < sr * 1.0:
    sys.exit("clip is shorter than 1 second")
sf.write(sys.argv[2], y, sr, subtype="PCM_16")
print(f"{len(y)/sr:.2f}")
"""


def _voice_file(name: str) -> str:
    import hashlib
    return f"voice-{hashlib.sha1(name.encode('utf-8')).hexdigest()[:12]}.wav"


def _multipart(fields: dict, file_field: str, filename: str, data: bytes) -> tuple[bytes, str]:
    import uuid
    b = f"----vieneu{uuid.uuid4().hex}"
    parts = []
    for k, v in fields.items():
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8"))
    parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
                 f"Content-Type: audio/wav\r\n\r\n".encode("utf-8") + data + b"\r\n")
    parts.append(f"--{b}--\r\n".encode("ascii"))
    return b"".join(parts), f"multipart/form-data; boundary={b}"


def _api(method: str, path: str, body: bytes | None = None, headers: dict | None = None,
         timeout: float = 120) -> tuple[int, dict]:
    conn = http.client.HTTPConnection(C.HOST, C.PORT, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        raw = r.read().decode("utf-8", "replace")
        try:
            return r.status, json.loads(raw)
        except ValueError:
            return r.status, {"raw": raw}
    finally:
        conn.close()


def _api_msg(body: dict) -> str:
    err_ = body.get("error")
    if isinstance(err_, dict):
        return str(err_.get("message"))
    return str(body.get("detail") or err_ or body)


def add_voice(name: str, clip: str, description: str, denoise: bool) -> Path:
    name = name.strip()
    if not _VOICE_NAME.fullmatch(name):
        raise UserError("voice name: 1-64 letters, digits, spaces, '.', '-' or '_'")
    if description and not _VOICE_NAME.fullmatch(description):
        raise UserError("description: 1-64 letters, digits, spaces, '.', '-' or '_'")
    src = Path(clip).expanduser().resolve()
    if not src.is_file():
        raise UserError(f"clip not found: {src}")
    if src.suffix.lower() not in _CLIP_EXTS:
        raise UserError(f"unsupported clip type {src.suffix}; use one of {sorted(_CLIP_EXTS)}")
    if src.stat().st_size > _MAX_CLIP_BYTES:
        raise UserError("clip larger than 20 MB; a 3-8 second clip is enough")

    C.TMP_DIR.mkdir(parents=True, exist_ok=True)
    tmp_wav = C.TMP_DIR / f"enroll-{os.getpid()}.wav"
    try:
        p = subprocess.run([str(C.venv_python()), "-I", "-c", _CONVERT, str(src), str(tmp_wav)],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env=C.service_env(), timeout=300)
        if p.returncode != 0 or not tmp_wav.is_file():
            tail = (p.stderr or p.stdout).strip().splitlines()[-1:] or ["unknown error"]
            raise UserError(f"could not decode the clip ({tail[0]}). For m4a/mp3 ffmpeg must be on PATH; "
                            "or convert the clip to WAV first.")
        seconds = float(p.stdout.strip() or 0)
        if seconds > 8.5:
            err(f"note: clip is {seconds:.1f}s; only the first ~8 s (after trimming silence) are used")

        ensure_server()
        body, ctype = _multipart({"name": name, "description": description,
                                  "denoise": "true" if denoise else "false"},
                                 "file", "clip.wav", tmp_wav.read_bytes())
        status, resp = _api("POST", "/v1/voices", body, {"Content-Type": ctype}, timeout=300)
        if status != 200:
            msg = _api_msg(resp)
            if status in (400, 409, 413):
                raise UserError(f"server refused the voice: {msg}")
            raise RuntimeError(f"server error {status}: {msg}")

        C.VOICES_DIR.mkdir(parents=True, exist_ok=True)
        dst = C.VOICES_DIR / _voice_file(name)
        os.replace(tmp_wav, dst)
        voices = C.load_voices()
        voices[name] = {"file": dst.name, "description": description, "denoise": denoise,
                        "source": src.name, "seconds": round(seconds, 2),
                        "added": datetime.now().isoformat(timespec="seconds")}
        C.save_voices(voices)
        return dst
    finally:
        try:
            tmp_wav.unlink()
        except OSError:
            pass


def remove_voice(name: str) -> None:
    voices = C.load_voices()
    v = voices.pop(name, None)
    if v is None:
        raise UserError(f"no saved voice '{name}' (saved: {', '.join(voices) or 'none'})")
    C.save_voices(voices)
    try:
        (C.VOICES_DIR / v.get("file", "")).unlink()
    except OSError:
        pass
    if health() is not None:
        from urllib.parse import quote
        status, resp = _api("DELETE", f"/local/voices/{quote(name, safe='')}", headers={C.SHUTDOWN_HEADER: "1"})
        if status not in (200, 404):
            err(f"warning: running server kept the voice until restart ({status}: {_api_msg(resp)})")


# ── CLI ──────────────────────────────────────────────────────────────────────

def main(argv=None) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    p = argparse.ArgumentParser(description="VieNeu-TTS (local) — Vietnamese/English text to WAV")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--text", help="text to speak")
    g.add_argument("--text-file", help="UTF-8 text file to speak")
    g.add_argument("--list-voices", action="store_true", help="list the available voices")
    g.add_argument("--status", action="store_true", help="show whether the server is running")
    g.add_argument("--stop", action="store_true", help="stop the server (after running requests)")
    g.add_argument("--add-voice", metavar="NAME", help="save your own voice from --clip (3-8 s of speech)")
    g.add_argument("--remove-voice", metavar="NAME", help="delete a voice saved with --add-voice")
    p.add_argument("--out", help="output .wav path (default: ROOT\\output\\tts-<time>.wav)")
    p.add_argument("--voice", help="voice id from --list-voices (default: the model's default voice)")
    p.add_argument("--clip", help="with --add-voice: audio clip (wav, m4a, mp3, flac, ogg, ...)")
    p.add_argument("--description", default="", help="with --add-voice: short label shown in --list-voices")
    p.add_argument("--no-denoise", action="store_true", help="with --add-voice: clip is already clean")
    a = p.parse_args(argv)

    try:
        if a.add_voice is not None:
            if not a.clip:
                raise UserError("--add-voice needs --clip FILE")
            t0 = time.monotonic()
            dst = add_voice(a.add_voice, a.clip, a.description.strip(), not a.no_denoise)
            err(f"voice '{a.add_voice.strip()}' saved in {time.monotonic() - t0:.1f}s; "
                f"use --voice \"{a.add_voice.strip()}\"")
            print(str(dst))
            return 0
        if a.remove_voice is not None:
            remove_voice(a.remove_voice.strip())
            err(f"voice '{a.remove_voice.strip()}' removed")
            return 0
        if a.status:
            h = health()
            print(json.dumps(h, ensure_ascii=False) if h else "not running")
            return 0
        if a.stop:
            return stop_server()
        if a.list_voices:
            saved = C.load_voices()
            for v in list_voices():
                if v["id"] in saved:
                    v["gender"] = "saved custom voice"
                extra = ", ".join(x for x in (v.get("gender"), v.get("description")) if x)
                aliases = v.get("aliases") or []
                print(f"{v['id']}" + (f"  ({extra})" if extra else "")
                      + (f"  aliases: {', '.join(aliases)}" if aliases else ""))
            return 0
        if a.text_file:
            try:
                text = Path(a.text_file).read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as e:
                raise UserError(f"cannot read --text-file as UTF-8: {e}")
        else:
            text = a.text
        text = text.strip()
        if not text:
            raise UserError("text is empty")
        if len(text) > C.MAX_INPUT_CHARS:
            raise UserError(f"text is {len(text):,} characters; the API accepts at most "
                            f"{C.MAX_INPUT_CHARS:,} per request. Split it into parts and call tts.py once per part.")
        if a.out:
            out = Path(a.out).expanduser()
        else:
            out = C.OUTPUT_DIR / f"tts-{datetime.now():%Y%m%d-%H%M%S-%f}.wav"
        if out.suffix.lower() != ".wav":
            raise UserError("--out must end in .wav")
        out = out.resolve()
        t0 = time.monotonic()
        synthesize(text, out, a.voice)
        err(f"done in {time.monotonic() - t0:.2f}s")
        print(str(out))
        return 0
    except UserError as e:
        err(f"error: {e}")
        return 2
    except KeyboardInterrupt:
        err("interrupted")
        return 130
    except Exception as e:  # noqa: BLE001
        err(f"error: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
