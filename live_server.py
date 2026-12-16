#!/usr/bin/env python3
"""
Live Spanish -> English subtitle server.

The Chrome extension (./extension) captures the audio of the tab you're watching
and streams it here as 16 kHz mono float32 PCM over a WebSocket. This server
chops the audio at natural pauses, runs Whisper locally (MLX, Apple GPU) with
task="translate", and sends English text back to be drawn over the video.

Messages sent to the extension (JSON):
  {"type": "partial", "text": "..."}   # in-progress guess for the current sentence
  {"type": "final",   "text": "..."}   # settled line
  {"type": "status",  "text": "..."}
  {"type": "translation", "id": ..., "text": "..."}   # on-screen subtitle, translated
  {"type": "cues", "cues": [{"start", "end", "text", "speaker"}]}   # look-ahead, in video time
  {"type": "la_status", "state": ..., "live": ..., "upto": ..., "done": ...}

YouTube look-ahead: for YouTube videos the extension sends the video URL and
player position, and lookahead.py fetches the audio itself and translates it
ahead of the viewer, so subtitles appear exactly when people speak.

Usage:
  ./live.sh                    # default: medium (~0.8s per line on an M4)
  ./live.sh --model large      # slightly better translation, ~2x slower
  ./live.sh --model small      # fastest (~0.3s), rougher translation
  ./live.sh --no-partials      # only show settled lines (less GPU work)
"""
import argparse
import asyncio
import difflib
import hashlib
import os
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import websockets
import mlx_whisper
from mlx_whisper.load_models import load_model

from lookahead import LookAhead, ensure_ytdlp

# mlx_whisper only keeps one model in memory; keep each one we use loaded so
# voice mode (fast model) and look-ahead (best model) don't reload every call.
_MODELS = {}


def _get_model(cls, model_path, dtype):
    key = (model_path, dtype)
    if key not in _MODELS:
        _MODELS[key] = load_model(model_path, dtype=dtype)
    return _MODELS[key]


sys.modules["mlx_whisper.transcribe"].ModelHolder.get_model = classmethod(_get_model)

try:
    from resemblyzer import VoiceEncoder  # voiceprints for telling speakers apart
except ImportError:
    VoiceEncoder = None

try:
    import webrtcvad  # proper speech detector; copes with audience/background noise
except ImportError:
    webrtcvad = None

SR = 16000
VAD_FRAME = 480  # 30 ms at 16 kHz

MODELS = {
    # "turbo" models aren't trained for translation, so we use the full ones.
    "large": "mlx-community/whisper-large-v3-mlx",
    "medium": "mlx-community/whisper-medium-mlx",
    "small": "mlx-community/whisper-small-mlx",
}

# Classic Whisper hallucinations on music / silence.
BANNED = re.compile(
    r"(thanks? (you )?for watching|subscribe|subtitles? by|amara\.org|"
    r"see you in the next|transcribed by|translated by)",
    re.I,
)


class Transcriber:
    """Runs every MLX call on one dedicated thread (MLX streams are per-thread)."""

    def __init__(self, repo: str, max_tokens: int = 80):
        self.repo = repo
        self.max_tokens = max_tokens
        self.executor = ThreadPoolExecutor(max_workers=1)

    def _run(self, audio: np.ndarray, prompt: str = None) -> str:
        result = mlx_whisper.transcribe(
            audio,
            path_or_hf_repo=self.repo,
            language="es",
            task="translate",
            temperature=0.0,
            condition_on_previous_text=False,
            initial_prompt=prompt or None,  # previous line(s) for continuity
            sample_len=self.max_tokens,     # stop runaway/hallucinated output early
            verbose=None,
        )
        out = []
        for seg in result["segments"]:
            if seg.get("no_speech_prob", 0) > 0.6 and seg.get("avg_logprob", 0) < -1.0:
                continue
            if seg.get("compression_ratio", 0) > 2.4:
                continue
            text = seg["text"].strip()
            if text and not BANNED.search(text):
                out.append(text)
        return " ".join(out)

    async def __call__(self, audio: np.ndarray, prompt: str = None) -> str:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.executor, self._run, audio, prompt)

    def _segments(self, audio, repo, prompt):
        result = mlx_whisper.transcribe(
            audio,
            path_or_hf_repo=repo,
            language="es",
            task="translate",
            temperature=(0.0, 0.2, 0.4),   # retry if the output looks like a loop
            condition_on_previous_text=False,
            initial_prompt=prompt or None,
            verbose=None,
        )
        return result["segments"]

    async def segments(self, audio: np.ndarray, repo: str, prompt: str = None):
        """Timestamped segments for a long window (look-ahead mode)."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.executor, self._segments, audio, repo, prompt)


def good_segment(seg) -> bool:
    if seg.get("no_speech_prob", 0) > 0.6 and seg.get("avg_logprob", 0) < -1.0:
        return False
    if seg.get("compression_ratio", 0) > 2.4:
        return False
    return not BANNED.search(seg["text"])


LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "live.log")
EXT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "extension")


def extension_fingerprint() -> str:
    """Changes whenever the extension's files on disk change (e.g. after an update),
    so the extension can tell it should reload itself."""
    h = hashlib.sha1()
    for name in sorted(os.listdir(EXT_DIR)):
        path = os.path.join(EXT_DIR, name)
        if os.path.isfile(path) and name.endswith((".js", ".json", ".html")):
            h.update(name.encode())
            with open(path, "rb") as f:
                h.update(f.read())
    return h.hexdigest()[:12]

# Chrome mode, chosen in the app window (written to this file; checked every second):
#   auto      – on-screen subtitles if there are any, else YouTube look-ahead, else listening
#   subtitles – only translate on-screen subtitles
#   lookahead – only YouTube look-ahead (never falls back to listening)
#   listen    – only listen to the tab's audio
MODE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".chrome_mode")
CHROME_MODES = ("auto", "subtitles", "lookahead", "listen")
MODE_STATUS = {
    "auto": "Listening…",
    "subtitles": "Waiting for on-screen subtitles…",
    "lookahead": None,  # the extension explains what it's waiting for
    "listen": "Listening…",
}


def read_mode() -> str:
    try:
        m = open(MODE_PATH).read().strip()
        return m if m in CHROME_MODES else "auto"
    except OSError:
        return "auto"


def log(msg: str):
    with open(LOG_PATH, "a") as f:
        f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")


def is_repeat(text: str, history) -> bool:
    """Whisper sometimes just echoes the context prompt back; catch near-duplicates."""
    t = text.lower().strip(" .…")
    for h in history[-2:]:
        h = h.lower().strip(" .…")
        if t in h or difflib.SequenceMatcher(None, t, h).ratio() > 0.8:
            return True
    return False


class TextTranslator:
    """Fast Spanish -> English *text* translation (for on-screen subtitles).
    Runs on the CPU (~150 ms per line on an M4) so it never competes with Whisper."""

    MODEL = "Helsinki-NLP/opus-mt-es-en"

    def __init__(self):
        import torch
        from transformers import MarianMTModel, MarianTokenizer
        torch.set_num_threads(4)
        self.torch = torch
        self.tok = MarianTokenizer.from_pretrained(self.MODEL)
        self.model = MarianMTModel.from_pretrained(self.MODEL).eval()
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.cache = {}
        self._run(["Hola, ¿qué tal?"])  # warm-up

    def _run(self, lines):
        todo = [l for l in lines if l not in self.cache]
        if todo:
            with self.torch.no_grad():
                batch = self.tok(todo, return_tensors="pt", padding=True, truncation=True, max_length=200)
                out = self.model.generate(**batch, num_beams=2, max_new_tokens=120)
            for src, ids in zip(todo, out):
                self.cache[src] = self.tok.decode(ids, skip_special_tokens=True)
            if len(self.cache) > 5000:
                self.cache.clear()
        return [self.cache[l] for l in lines]

    async def __call__(self, lines):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.executor, self._run, lines)


def split_subtitle(text: str):
    """Split a subtitle into translatable pieces, keeping dialogue dashes
    ("- ¿Vienes? - No.") so each speaker's line is translated on its own."""
    pieces = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        is_dialogue = re.match(r"[-–—]", line) is not None
        parts = re.split(r"\s(?=[-–—]\s?\S)", line) if is_dialogue else [line]
        pieces.extend(p.strip() for p in parts if p.strip())
    return pieces


def split_sentences(line: str):
    """'¿Qué haces aquí? Te dije que no.' -> ['¿Qué haces aquí?', 'Te dije que no.']"""
    parts = re.split(r"(?<=[.!?…])\s+(?=[¿¡\"«A-ZÁÉÍÓÚÑ])", line)
    return [p for p in parts if p.strip()]


class SpeakerTracker:
    """Online speaker clustering: each line's voiceprint is matched to the
    closest known voice, or starts a new speaker if nothing is similar enough."""

    def __init__(self, threshold: float, max_speakers: int):
        self.encoder = VoiceEncoder("cpu", verbose=False)
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.threshold = threshold
        self.max_speakers = max_speakers
        self.encoder.embed_utterance(np.zeros(SR, np.float32))  # warm-up (JIT)
        self.reset()

    def reset(self):
        self.centroids, self.counts = [], []

    def _embed(self, audio):
        if len(audio) < int(0.8 * SR):
            return None  # too short to judge reliably
        return self.encoder.embed_utterance(audio)

    def _match(self, emb):
        if not self.centroids:
            return None, 0.0
        sims = [float(c @ emb) for c in self.centroids]
        i = int(np.argmax(sims))
        return i, sims[i]

    async def assign(self, audio, update=True):
        """Return (speaker_id or None, similarity)."""
        loop = asyncio.get_running_loop()
        emb = await loop.run_in_executor(self.executor, self._embed, audio)
        if emb is None:
            return None, 0.0
        i, sim = self._match(emb)
        if i is not None and (sim >= self.threshold or len(self.centroids) >= self.max_speakers):
            if update:
                n = min(self.counts[i], 20)  # keep adapting to the voice
                c = self.centroids[i] * n + emb
                self.centroids[i] = c / np.linalg.norm(c)
                self.counts[i] += 1
            return i, sim
        if not update:
            return None, sim
        if len(audio) < int(1.5 * SR):
            # Too short to trust as a brand-new voice (often laughter/noise):
            # attribute it to the closest known speaker, or leave it unknown.
            return i, sim
        self.centroids.append(emb / np.linalg.norm(emb))
        self.counts.append(1)
        return len(self.centroids) - 1, sim


class Session:
    def __init__(self, ws, tr: Transcriber, args, speakers=None):
        self.ws, self.tr, self.a = ws, tr, args
        self.t_start = time.monotonic()
        self.received = 0.0         # seconds of audio received from the browser
        self.buf = np.zeros(0, np.float32)
        self.silence = 0.0          # seconds of trailing non-speech
        self.heard_speech = False   # does buf contain anything worth transcribing?
        self.last_partial = 0.0
        self.infer_time = 0.5       # rolling estimate of how long Whisper takes
        self.history = []           # recent English lines, used as context
        self.speakers = speakers
        self.last_speaker = None
        if speakers:
            speakers.reset()
        self.vad = webrtcvad.Vad(args.vad) if webrtcvad else None
        self.vad_rem = np.zeros(0, np.float32)
        self.closed = False
        self.paused = False         # True while the page shows its own subtitles
        self.la = None              # LookAhead, while translating a YouTube video ahead

    def _is_speech(self, frame: np.ndarray) -> bool:
        rms = float(np.sqrt(np.mean(frame ** 2)))
        if rms < self.a.silence:
            return False
        if self.vad is None:
            return True
        pcm = (np.clip(frame, -1, 1) * 32767).astype(np.int16).tobytes()
        return self.vad.is_speech(pcm, SR)

    def feed(self, chunk: np.ndarray):
        if not len(chunk) or self.paused:
            return
        self.received += len(chunk) / SR
        self.buf = np.concatenate([self.buf, chunk])
        frames = np.concatenate([self.vad_rem, chunk])
        n = len(frames) // VAD_FRAME * VAD_FRAME
        for i in range(0, n, VAD_FRAME):
            if self._is_speech(frames[i:i + VAD_FRAME]):
                self.silence = 0.0
                self.heard_speech = True
            else:
                self.silence += VAD_FRAME / SR
        self.vad_rem = frames[n:]
        # Nothing but silence so far: keep only a short lead-in.
        if not self.heard_speech and len(self.buf) > SR:
            self.buf = self.buf[-SR // 2:]

    def quiet_cut(self) -> int:
        """Index of the quietest 100 ms in the last 1 s (avoid cutting mid-word)."""
        w, n = SR // 10, len(self.buf)
        best, best_i = None, n
        for i in range(max(0, n - SR), n - w + 1, w // 2):
            e = float(np.mean(self.buf[i:i + w] ** 2))
            if best is None or e < best:
                best, best_i = e, i + w // 2
        return best_i

    def prompt(self) -> str:
        if not self.a.context or not self.history:
            return None
        return " ".join(self.history)[-200:]

    async def run(self, audio):
        t0 = time.monotonic()
        text = await self.tr(audio, self.prompt())
        dt = time.monotonic() - t0
        self.infer_time = 0.7 * self.infer_time + 0.3 * dt
        return text, dt

    async def send(self, kind: str, text: str, speaker=None):
        msg = {"type": kind, "text": text}
        if speaker is not None:
            msg["speaker"] = speaker
        await self.ws.send(json.dumps(msg))

    async def run_with_speaker(self, audio, update=True):
        """Transcribe and identify the speaker at the same time."""
        if not self.speakers:
            text, dt = await self.run(audio)
            return text, dt, None, 0.0
        (text, dt), (spk, sim) = await asyncio.gather(
            self.run(audio), self.speakers.assign(audio, update))
        return text, dt, spk, sim

    async def loop(self):
        try:
            while not self.closed:
                await asyncio.sleep(0.05)
                if not self.heard_speech:
                    continue
                dur = len(self.buf) / SR
                cut = None
                if dur >= self.a.min_chunk and self.silence >= self.a.pause:
                    cut = len(self.buf)
                elif dur >= self.a.max_chunk:
                    cut = self.quiet_cut()

                if cut is not None:
                    reason = "pause" if cut == len(self.buf) else "max"
                    audio, self.buf = self.buf[:cut], self.buf[cut:]
                    self.heard_speech = len(self.buf) > SR // 10
                    # Stay live: if we've fallen behind, drop the oldest audio
                    # instead of letting the delay snowball.
                    limit = int(self.a.max_chunk * SR)
                    skipped = 0.0
                    if len(audio) > limit:
                        skipped = (len(audio) - limit) / SR
                        print(f"  (behind - skipped {skipped:.1f}s of audio)", flush=True)
                        audio = audio[-limit:]
                    text, dt, spk, sim = await self.run_with_speaker(audio)
                    if spk is None:
                        spk = self.last_speaker  # too short to tell: assume same person
                    raw = text
                    if text and is_repeat(text, self.history):
                        text = ""  # echo of the previous line
                    if text:
                        self.history = (self.history + [text])[-3:]
                        self.last_speaker = spk
                        who = f"S{spk + 1}: " if spk is not None else ""
                        print(f"[{dt:4.1f}s] {who}{text}", flush=True)
                    wall = time.monotonic() - self.t_start
                    log(f"FINAL audio={len(audio) / SR:.1f}s infer={dt:.2f}s "
                        f"reason={reason} "
                        f"recv={self.received:.1f}s wall={wall:.1f}s drift={wall - self.received:.1f}s "
                        f"backlog={len(self.buf) / SR:.1f}s skipped={skipped:.1f} "
                        f"speaker={spk} sim={sim:.2f} "
                        f"text={raw!r}{' (DROPPED as repeat)' if raw and not text else ''}")
                    await self.send("final", text, spk)  # empty final clears the partial
                    self.last_partial = time.monotonic()
                elif self.a.partials and 0.6 <= dur < self.a.max_chunk - self.infer_time:
                    # Don't let partials hog the GPU / delay the real line.
                    every = max(self.a.partial_every, 1.5 * self.infer_time)
                    if time.monotonic() - self.last_partial >= every:
                        text, dt, spk, _ = await self.run_with_speaker(self.buf.copy(), update=False)
                        log(f"partial audio={dur:.1f}s infer={dt:.2f}s speaker={spk} text={text!r}")
                        self.last_partial = time.monotonic()
                        if text:
                            await self.send("partial", text, spk)
        except websockets.ConnectionClosed:
            pass


async def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--model", choices=MODELS, default="medium")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--silence", type=float, default=0.005, help="RMS below this counts as silence")
    p.add_argument("--pause", type=float, default=0.25, help="seconds of non-speech that end a line")
    p.add_argument("--min-chunk", type=float, default=0.8, help="min seconds of audio per line")
    p.add_argument("--max-chunk", type=float, default=3.0, help="force a line after this many seconds")
    p.add_argument("--partial-every", type=float, default=0.7)
    p.add_argument("--max-tokens", type=int, default=80, help="max tokens per line")
    p.add_argument("--vad", type=int, default=2, choices=[0, 1, 2, 3], help="speech detector strictness")
    p.add_argument("--no-context", dest="context", action="store_false",
                   help="don't feed the previous line to Whisper")
    p.add_argument("--no-partials", dest="partials", action="store_false")
    p.add_argument("--no-speakers", dest="speakers", action="store_false",
                   help="don't colour subtitles by speaker")
    p.add_argument("--speaker-threshold", type=float, default=0.72,
                   help="voice similarity needed to count as the same person (0-1)")
    p.add_argument("--max-speakers", type=int, default=6)
    p.add_argument("--lookahead-model", choices=MODELS, default="large",
                   help="model for YouTube look-ahead subtitles (has time to use the best one)")
    p.add_argument("--no-text-translation", dest="text_translation", action="store_false",
                   help="don't load the subtitle (text) translator")
    p.add_argument("--exit-with-parent", action="store_true", help=argparse.SUPPRESS)
    args = p.parse_args()

    if args.exit_with_parent:
        # Launched by the menu bar app: quit if it goes away.
        parent = os.getppid()

        async def watchdog():
            while True:
                await asyncio.sleep(2)
                if os.getppid() != parent:
                    os._exit(0)
        asyncio.get_running_loop().create_task(watchdog())

    ensure_ytdlp(log)  # YouTube look-ahead needs an up-to-date yt-dlp
    tr = Transcriber(MODELS[args.model], args.max_tokens)
    print(f"Loading Whisper '{args.model}' (first run downloads it)...", flush=True)
    await tr(np.zeros(SR, np.float32))  # warm-up so the first caption is fast
    if args.lookahead_model != args.model:
        print(f"Loading Whisper '{args.lookahead_model}' for YouTube look-ahead...", flush=True)
        await tr.segments(np.zeros(SR, np.float32), MODELS[args.lookahead_model])
    speakers = None
    if args.speakers and VoiceEncoder is not None:
        print("Loading speaker detection...", flush=True)
        speakers = SpeakerTracker(args.speaker_threshold, args.max_speakers)
    text_tr = None
    if args.text_translation:
        try:
            print("Loading subtitle translator...", flush=True)
            text_tr = TextTranslator()
        except Exception as e:
            print(f"Subtitle translator unavailable: {e!r}", flush=True)

    async def translate_subtitle(s, msg_id, text):
        t0 = time.monotonic()
        # The model sometimes drops a second sentence, so translate sentence by
        # sentence and stitch each subtitle line back together.
        lines = [split_sentences(p) for p in split_subtitle(text)]
        flat = [sent for line in lines for sent in line]
        out = iter(await text_tr(flat) if flat else [])
        english = "\n".join(" ".join(next(out) for _ in line) for line in lines)
        log(f"SUBTITLE {1000 * (time.monotonic() - t0):.0f}ms {text!r} -> {english!r}")
        print(f"[sub {1000 * (time.monotonic() - t0):.0f}ms] {english}", flush=True)
        try:
            await s.ws.send(json.dumps({"type": "translation", "id": msg_id, "text": english}))
        except websockets.ConnectionClosed:
            pass

    async def handle_control(s, msg):
        kind = msg.get("type")
        if kind == "translate" and text_tr is not None:
            asyncio.create_task(translate_subtitle(s, msg.get("id"), msg.get("text", "")))
        elif kind == "pause":
            s.paused = bool(msg.get("paused"))
            if s.paused:
                s.buf = np.zeros(0, np.float32)
                s.heard_speech = False
            print(f"Audio listening {'paused – using on-screen subtitles' if s.paused else 'resumed'}.", flush=True)
        elif kind == "lookahead":
            log(f"LOOKAHEAD requested {msg.get('url')} t={msg.get('t')} behind={msg.get('behind')} mode={mode[0]}")
            if mode[0] not in ("auto", "lookahead"):
                return
            start_lookahead(s, msg.get("url", ""), float(msg.get("t") or 0), msg.get("behind"))
        elif kind == "lookahead_stop":
            stop_lookahead(s)
        elif kind == "player" and s.la is not None:
            t = float(msg.get("t") or 0)
            behind = msg.get("behind")
            # Restart from the new position if it's outside what we fetched – or if we
            # haven't lined up yet (we can't tell where a jump lands until we have).
            jumped_early = msg.get("seek") and s.la.offset is None
            if not s.la.failed and (jumped_early or not s.la.covers(t)):
                log(f"LOOKAHEAD jump to {t:.1f}s (behind live: {behind}) outside fetched range: restarting there")
                start_lookahead(s, s.la.url, t, behind)
            else:
                s.la.player_update(t, time.time(), float(msg.get("rate") or 1.0),
                                   bool(msg.get("paused")), bool(msg.get("seek")), behind)

    def start_lookahead(s, url, t, behind=None):
        stop_lookahead(s)
        if not re.match(r"https://www\.youtube\.com/watch\?v=[\w-]{11}$", url):
            return

        async def send(obj):
            try:
                await s.ws.send(json.dumps(obj))
            except websockets.ConnectionClosed:
                pass
        if speakers:
            speakers.reset()
        s.la = LookAhead(url, t, tr, MODELS[args.lookahead_model], speakers, send, log, good_segment,
                         float(behind) if behind is not None else None)
        s.buf = np.zeros(0, np.float32)
        s.heard_speech = False
        print(f"Look-ahead subtitles for {url} (from {t:.0f}s)", flush=True)

    def stop_lookahead(s):
        if s.la is not None:
            s.la.stop()
            s.la = None

    mode = [read_mode()]
    sessions = set()

    async def send_mode(s):
        try:
            await s.ws.send(json.dumps({"type": "mode", "mode": mode[0]}))
            if MODE_STATUS[mode[0]] and (mode[0] != "auto" or s.la is None):
                await s.send("status", MODE_STATUS[mode[0]])
        except websockets.ConnectionClosed:
            pass

    async def watch_mode():
        while True:
            await asyncio.sleep(1.0)
            m = read_mode()
            if m == mode[0]:
                continue
            mode[0] = m
            print(f"Chrome mode: {m}", flush=True)
            for s in list(sessions):
                if m in ("subtitles", "listen"):
                    stop_lookahead(s)
                s.buf = np.zeros(0, np.float32)
                s.heard_speech = False
                await send_mode(s)
    asyncio.get_running_loop().create_task(watch_mode())

    async def handler(ws):
        if ws.request is not None and ws.request.path == "/version":
            # The extension asking whether its files changed (not a browser session).
            await ws.send(json.dumps({"type": "ext_version", "fingerprint": extension_fingerprint()}))
            return
        print("Browser connected.", flush=True)
        open(LOG_PATH, "w").write(f"model={args.model} max_chunk={args.max_chunk} pause={args.pause} mode={mode[0]}\n")
        s = Session(ws, tr, args, speakers)
        sessions.add(s)
        task = asyncio.create_task(s.loop())
        try:
            await send_mode(s)
            async for msg in ws:
                if isinstance(msg, bytes):
                    chunk = np.frombuffer(msg, dtype=np.float32)
                    if s.la is not None and not s.la.failed:
                        s.la.tab_audio(chunk)  # look-ahead has it covered; voice mode rests
                    elif mode[0] in ("auto", "listen"):
                        s.feed(chunk)
                else:
                    await handle_control(s, json.loads(msg))
        except websockets.ConnectionClosed:
            pass
        finally:
            s.closed = True
            sessions.discard(s)
            stop_lookahead(s)
            task.cancel()
            print("Browser disconnected.", flush=True)

    async with websockets.serve(handler, "localhost", args.port, max_size=None):
        print(f"Ready on ws://localhost:{args.port} — click the extension icon on your YouTube tab.", flush=True)
        await asyncio.Future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass

