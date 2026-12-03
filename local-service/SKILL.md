---
name: vieneu-tts
description: Use when you need to turn Vietnamese or English text into speech (a WAV file) on this machine — e.g. "đọc đoạn này thành giọng nói", "tạo file âm thanh", narration, voice-over, text-to-speech, TTS. Runs VieNeu-TTS locally on the GPU through tts.py; no cloud API, no key.
---

# VieNeu-TTS (local text-to-speech)

Converts Vietnamese (and English) text to a 48 kHz mono WAV with the local
VieNeu-TTS v3 Turbo model. The server starts by itself on first use (first start
after a reboot: ~20–40 s; later calls: ~1–2 s for a sentence) and stops after
60 idle minutes, freeing the GPU.

## Commands

The same command works in PowerShell and in Git Bash. Use exactly these paths.

Speak a short text:

```
D:/Tools/vieneu-tts/repo/.venv/Scripts/python.exe D:/Tools/vieneu-tts/repo/local-service/tts.py --text "Xin chào các bạn." --out "output/hello.wav"
```

Speak a long text or text with quotes/newlines — write it to a UTF-8 file first:

```
D:/Tools/vieneu-tts/repo/.venv/Scripts/python.exe D:/Tools/vieneu-tts/repo/local-service/tts.py --text-file "script.txt" --out "output/script.wav"
```

Choose a voice (`--voice`), or list the voices:

```
D:/Tools/vieneu-tts/repo/.venv/Scripts/python.exe D:/Tools/vieneu-tts/repo/local-service/tts.py --list-voices
D:/Tools/vieneu-tts/repo/.venv/Scripts/python.exe D:/Tools/vieneu-tts/repo/local-service/tts.py --text "Bản tin hôm nay." --voice "Mai Anh" --out "news.wav"
```

Custom (cloned) voices saved on this machine show up in `--list-voices` as
"saved custom voice". If the user asks for "my voice" / "giọng của tôi", look
there and pass that name with `--voice`. To save a new one from a 3–8 s clip
(only when the user asks and provides the clip):

```
D:/Tools/vieneu-tts/repo/.venv/Scripts/python.exe D:/Tools/vieneu-tts/repo/local-service/tts.py --add-voice "Tên giọng" --clip "path/to/clip.m4a"
```

## Rules

- On success the **last line of stdout is the absolute path of the WAV**; progress
  goes to stderr. Exit code 2 = bad input (message says why), 1 = other error.
- `--out` is relative to the current directory and must end in `.wav`; parent
  folders are created. Without `--out` the file goes to `D:/Tools/vieneu-tts/output/`.
- At most **20,000 characters per call**. For longer text, split it at paragraph
  or sentence boundaries, call once per part, and join the WAVs if needed.
- Write numbers, dates and abbreviations the way they should be read when it
  matters ("hai nghìn không trăm hai mươi sáu" rather than "2026").
- Calls from several projects at once are fine: they share one server; a busy
  server is retried automatically.
- The first call may take up to a few minutes if the model has to be downloaded;
  let it run (use a timeout of at least 10 minutes for that call).
- Status / stop: `--status`, `--stop`. Logs: `D:/Tools/vieneu-tts/logs/server.log`.
