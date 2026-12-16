"""
Look-ahead subtitles for YouTube.

Instead of waiting to *hear* each sentence in the tab, the server fetches the
video's audio straight from YouTube and translates it ahead of where you are
watching. Each subtitle then carries its exact time in the video, so the
extension can show it the moment the person starts speaking.

  • Normal videos: audio is fetched from the current position, ~60× faster
    than real time, so the translator quickly gets minutes ahead.
  • Live streams: you watch ~25 s behind live (or wherever you've rewound to);
    the translator downloads the stream's numbered 5 s audio pieces from your
    position onwards. YouTube keeps every piece back to the start of the
    stream, even though its playlist only lists the last hour.

Timing: for live streams the fetched audio is lined up with what the tab is
actually playing by matching the two audio signals (cross-correlation), so
subtitles stay in sync no matter how YouTube buffers.
"""
import asyncio
import math
import os
import re
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
import shutil
import subprocess
import threading
import time

import numpy as np
from scipy.signal import fftconvolve

SR = 16000
HERE = os.path.dirname(os.path.abspath(__file__))
YTDLP = os.path.join(HERE, "bin", "yt-dlp")

WINDOW_S = 24.0          # audio per Whisper call (Whisper works in 30 s windows)
LIVE_WINDOW_S = 8.0      # live: smaller windows so cues are ready well before the viewer
VOD_AHEAD_MAX_S = 90.0   # don't translate more than this far ahead (a long sprint heats laptops)
READY_AHEAD_S = 8.0      # "ready" once this much is translated ahead of the viewer
LIVE_LEAD_IN_S = 20.0    # live: start fetching this far before the viewer's position
SYNC_GIVE_UP = 10        # live: failed matches (≈3 s apart) before falling back to listening
MAX_CUE_CHARS = 84       # split long sentences into ~2-line subtitles


YTDLP_DOWNLOAD = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_macos"


def ensure_ytdlp(log=print):
    """Install the standalone yt-dlp if it's missing, otherwise update it.
    YouTube changes often and old versions stop working, so this runs (in the
    background) every time the server starts."""
    def work():
        try:
            if not os.path.exists(YTDLP):
                os.makedirs(os.path.dirname(YTDLP), exist_ok=True)
                subprocess.run(["curl", "-sSfL", "-o", YTDLP + ".part", YTDLP_DOWNLOAD],
                               check=True, timeout=300)
                os.chmod(YTDLP + ".part", 0o755)
                os.replace(YTDLP + ".part", YTDLP)
                log("yt-dlp installed")
            else:
                out = subprocess.run([YTDLP, "-U"], capture_output=True, text=True, timeout=300)
                last = (out.stdout or out.stderr).strip().splitlines()
                log(f"yt-dlp: {last[-1] if last else 'checked'}")
        except Exception as e:
            log(f"yt-dlp install/update failed: {e!r}")
    threading.Thread(target=work, daemon=True).start()


def live_info(stream: str):
    """From a live HLS playlist: (segment seconds, newest segment number, segment URL template).
    The template has '{sq}' where the segment number goes, or is None if unrecognised."""
    with urllib.request.urlopen(stream, timeout=15) as r:
        text = r.read().decode("utf-8", "replace")
    target = re.search(r"#EXT-X-TARGETDURATION:(\d+(?:\.\d+)?)", text)
    first_sq = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", text)
    count = text.count("#EXTINF")
    seg = float(target.group(1)) if target else 5.0
    head = int(first_sq.group(1)) + count - 1 if first_sq and count else None
    url = next((l for l in text.splitlines() if l.startswith("http")), "")
    tpl = re.sub(r"/sq/\d+/", "/sq/{sq}/", url, count=1) if "/sq/" in url else None
    if tpl:
        # Drop the per-piece version tag (e.g. goap/lmt=24): it changes partway through
        # some streams, and pieces are served fine without it.
        tpl = re.sub(r"/goap/[^/]+/", "/", tpl)
    return seg, head, tpl


def fetch_segment(tpl: str, sq: int):
    """One numbered live audio piece (bytes), or None if it doesn't exist yet."""
    for attempt in range(3):
        try:
            with urllib.request.urlopen(tpl.replace("{sq}", str(sq)), timeout=20) as r:
                data = r.read()
            return data or None
        except urllib.error.HTTPError as e:
            if e.code in (404, 204):
                return None
            if attempt == 2:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(1.0)


def ffmpeg_path():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


_resolved = {}  # video URL -> (time, stream URL, is_live); saves ~6 s when jumping around


def resolve_stream(url: str):
    """Ask yt-dlp for a direct audio-only URL. Returns (stream_url, is_live).
    Prefers YouTube's HLS audio (233/234): it arrives ~60× faster than real time
    and seeks instantly, while the plain audio file is throttled to ~2×."""
    hit = _resolved.get(url)
    if hit and time.time() - hit[0] < (600 if hit[2] else 3600):
        return hit[1], hit[2]
    out = subprocess.run(
        [YTDLP, "-q", "--no-warnings", "--no-playlist", "-f", "234/233/bestaudio/best",
         "--print", "is_live", "--print", "urls", url],
        capture_output=True, text=True, timeout=90)
    lines = out.stdout.splitlines()
    urls = [l for l in lines if l.startswith("http")]
    if out.returncode != 0 or not urls:
        err = (out.stderr or "yt-dlp failed").strip().splitlines() or ["yt-dlp failed"]
        raise RuntimeError(err[-1][:200])
    live = lines[0].strip() == "True"
    _resolved[url] = (time.time(), urls[0], live)
    return urls[0], live


class Fetcher:
    """Streams 16 kHz mono audio from YouTube into memory (in a thread).
    Sample indexes are absolute (from where the fetch started) even after
    old audio has been trimmed away."""

    def __init__(self, stream: str, live: bool, start_s: float = 0.0, live_index: int = -14,
                 seg_tpl: str = None, start_sq: int = None, head_sq: int = None):
        self.live = live
        self.start_s = start_s
        self.live_index = live_index
        self.seg_tpl, self.start_sq = seg_tpl, start_sq  # live: download numbered pieces ourselves
        self.head_sq = head_sq  # newest piece when we started (anything before it must exist)
        self.chunks, self.total, self.base = [], 0, 0
        self.lock = threading.Lock()
        self.done = False
        self.error = None
        self.proc = None
        self.consumer_pos = 0  # set by the translator (for back-pressure)
        self.stopped = False
        threading.Thread(target=self._run, args=(stream,), daemon=True).start()

    def _run(self, stream):
        try:
            if self.seg_tpl is not None:
                cmd = [ffmpeg_path(), "-loglevel", "error", "-f", "aac", "-i", "pipe:0",
                       "-vn", "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"]
                self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                             stderr=subprocess.DEVNULL)
                threading.Thread(target=self._feed_segments, daemon=True).start()
                self._read()
                return
            cmd = [ffmpeg_path(), "-nostdin", "-loglevel", "error"]
            if self.live:
                cmd += ["-live_start_index", str(self.live_index)]  # how many pieces back from live
            elif self.start_s > 0:
                cmd += ["-ss", f"{self.start_s:.2f}"]
            cmd += ["-i", stream, "-vn", "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"]
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self._read()
        except Exception as e:
            self.error = self.error or str(e)
        finally:
            self.done = True

    def _read(self):
        while not self.stopped:
            if not self.live and self.total - self.consumer_pos > 600 * SR:
                time.sleep(0.5)  # far enough ahead; don't hog the network
                continue
            data = self.proc.stdout.read(SR * 4 // 2)  # 0.5 s
            if not data:
                break
            arr = np.frombuffer(data[: len(data) // 4 * 4], dtype=np.float32)
            with self.lock:
                self.chunks.append(arr)
                self.total += len(arr)

    def _feed_segments(self):
        """Live: download pieces start_sq, start_sq+1, … (6 at a time) into ffmpeg,
        then keep up with the live edge, waiting for each new piece."""
        sq, pending = self.start_sq, {}
        at_edge, missing = False, 0
        try:
            with ThreadPoolExecutor(6) as pool:
                while not self.stopped:
                    if self.total - self.consumer_pos > 600 * SR:
                        time.sleep(0.5)  # far enough ahead of the viewer
                        continue
                    for n in range(sq, sq + (1 if at_edge else 6)):
                        if n not in pending:
                            pending[n] = pool.submit(fetch_segment, self.seg_tpl, n)
                    data = pending.pop(sq).result()
                    if data is None and self.head_sq is not None and sq < self.head_sq - 1:
                        missing += 1          # should exist: not "waiting for live"
                        if missing >= 3:
                            raise RuntimeError("YouTube won't serve this part of the stream")
                        time.sleep(1.0)
                        continue
                    missing = 0
                    if data is None:          # not published yet: we're at live
                        for f in pending.values():
                            f.cancel()
                        pending.clear()
                        at_edge = True
                        time.sleep(1.0)
                        continue
                    self.proc.stdin.write(data)
                    self.proc.stdin.flush()
                    sq += 1
        except Exception as e:
            self.error = f"downloading audio piece {sq}: {e}"
        finally:
            try:
                self.proc.stdin.close()
            except Exception:
                pass

    def available(self) -> int:
        return self.total

    def get(self, start: int, end: int) -> np.ndarray:
        with self.lock:
            if len(self.chunks) > 1:
                self.chunks = [np.concatenate(self.chunks)]
            buf = self.chunks[0] if self.chunks else np.zeros(0, np.float32)
            base = self.base
        return buf[max(0, start - base):max(0, end - base)]

    def trim(self, keep_from: int):
        """Forget audio before `keep_from` (keeps memory flat on long streams)."""
        with self.lock:
            cut = keep_from - self.base
            if cut < 60 * SR or not self.chunks:
                return
            buf = np.concatenate(self.chunks)
            self.chunks = [buf[cut:].copy()]
            self.base += cut

    def stop(self):
        self.stopped = True
        if self.proc and self.proc.poll() is None:
            self.proc.kill()


def decimate(x: np.ndarray, f: int = 4) -> np.ndarray:
    n = len(x) // f * f
    return x[:n].reshape(-1, f).mean(axis=1)


def locate(snippet: np.ndarray, region: np.ndarray):
    """Find where `snippet` occurs in `region` (both 4 kHz).
    Returns (index of snippet END in region, confidence 0..1) or (None, score)."""
    if len(region) < len(snippet) + 10 or np.std(snippet) < 1e-3:
        return None, 0.0
    s = (snippet - snippet.mean()) / (np.linalg.norm(snippet - snippet.mean()) + 1e-9)
    corr = fftconvolve(region, s[::-1], mode="valid")
    # Normalise by the energy of each region window.
    c2 = np.concatenate([[0.0], np.cumsum(region.astype(np.float64) ** 2)])
    c1 = np.concatenate([[0.0], np.cumsum(region.astype(np.float64))])
    n = len(s)
    win_sum = c1[n:] - c1[:-n]
    win_sq = c2[n:] - c2[:-n]
    denom = np.sqrt(np.maximum(win_sq - win_sum ** 2 / n, 1e-12))
    ncc = corr / denom
    i = int(np.argmax(ncc))
    score = float(ncc[i])
    return (i + n, score) if score > 0.45 else (None, score)


class LookAhead:
    """Fetch → translate ahead → send timed cues, for one YouTube video."""

    def __init__(self, url, player_t, transcriber, repo, speakers, send, log, filters, behind=None):
        self.url = url
        self.behind = behind     # live: seconds the viewer is behind the live edge (from the player)
        self.tr, self.repo, self.speakers = transcriber, repo, speakers
        self.send, self.log, self.filters = send, log, filters
        self.player = (player_t, time.time(), 1.0, False)   # (t, wall, rate, paused)
        self.start = max(0.0, player_t - 2.0)
        self.live = None         # unknown until yt-dlp answers
        self.fetcher = None
        # Player time of fetched sample 0 (known for normal videos, found by matching for live).
        self.offset = None
        self.tab = []            # recent tab audio: list of (wall_end, samples)
        self.pos = 0             # next fetched sample to translate
        self.processed_to = 0    # fetched sample up to which we have cues
        self.pending = []        # cues waiting for the live offset to be known
        self.prompt = ""
        self.state = "starting"
        self.closed = False
        self.last_align = 0.0
        self.align_fails = 0
        self.expect = None       # live: (wall time, fetched sample) where we expect the viewer
        self.trans_start = None  # first fetched sample we translated
        self.task = asyncio.get_running_loop().create_task(self.run())

    # ---- inputs from the session -------------------------------------
    def player_update(self, t, wall, rate=1.0, paused=False, seek=False, behind=None):
        self.player = (t, wall, rate, paused)
        if behind is not None:
            self.behind = behind
        if seek and self.live:
            self.last_align = 0.0  # re-match the stream after a jump

    def player_time(self, wall=None):
        t, w, rate, paused = self.player
        if paused:
            return t
        return t + ((wall or time.time()) - w) * rate

    def covers(self, t):
        """Is player time t inside (or just past) what we've fetched / are translating?"""
        if self.offset is None:
            return True
        if not self.live:
            return self.offset - 0.5 <= t <= self.upto() + 20.0
        v = (t - self.offset) * SR  # fetched sample the viewer is at
        first = max(self.fetcher.base, self.trans_start if self.trans_start is not None else 0)
        return first - SR <= v <= self.fetcher.available() + 5 * SR

    def tab_audio(self, chunk):
        """Tab audio as it plays; used to line up live streams."""
        if not self.live:
            return
        self.tab.append((time.time(), chunk))
        total = 0
        for i in range(len(self.tab) - 1, -1, -1):
            total += len(self.tab[i][1])
            if total > 12 * SR:
                self.tab = self.tab[i:]
                break

    @property
    def failed(self):
        return self.state == "failed"

    def stop(self):
        self.closed = True
        if self.fetcher:
            self.fetcher.stop()
        self.task.cancel()

    # ---- helpers -----------------------------------------------------
    def upto(self):
        """Player time up to which subtitles have been sent."""
        return None if self.offset is None else self.processed_to / SR + self.offset

    def ahead(self):
        return 0.0 if self.offset is None else self.upto() - self.player_time()

    def finished(self):
        f = self.fetcher
        return bool(f and f.done and not f.error and not self.live and self.pos >= f.available() - SR // 2)

    async def status(self, state, msg=""):
        if state == "failed" and self.state != "failed":
            self.log(f"LOOKAHEAD failed: {msg}")
        self.state = state
        await self.send({"type": "la_status", "state": state, "message": msg, "live": self.live,
                         "ahead": round(self.ahead(), 1), "from": self.offset, "upto": self.upto(),
                         "done": self.finished()})

    def align(self):
        """Live: find the fetched sample the tab is playing right now."""
        if not self.tab:
            return None
        wall_end = self.tab[-1][0] - 0.1  # capture → arrival latency
        snip = np.concatenate([c for _, c in self.tab])[-6 * SR:]
        if len(snip) < 5 * SR or np.sqrt(np.mean(snip ** 2)) < 0.005:
            return None  # nothing (audible) playing yet
        avail = self.fetcher.available()
        if self.offset is not None:
            guess = (self.player_time(wall_end) - self.offset) * SR
        elif self.expect is not None:
            guess = self.expect[1] + (wall_end - self.expect[0]) * SR
        else:
            guess = None
        if guess is not None and self.align_fails >= 3:
            guess = None if self.offset is None else guess  # not where we expected: search everything
        if guess is not None:
            lo, hi = int(guess - 120 * SR), int(guess + 120 * SR)
        elif self.align_fails >= 3:
            lo, hi = avail - 1800 * SR, avail
        else:
            lo, hi = avail - 150 * SR, avail
        lo, hi = max(self.fetcher.base, lo), min(avail, hi)
        region = self.fetcher.get(lo, hi)
        idx, score = locate(decimate(snip), decimate(region))
        if idx is None:
            self.log(f"LOOKAHEAD align failed score={score:.2f} "
                     f"(searched {(avail - hi) / SR:.0f}-{(avail - lo) / SR:.0f}s behind the fetched edge)")
            return False
        fetched_end = lo + idx * 4
        new_offset = self.player_time(wall_end) - fetched_end / SR
        if self.offset is not None and abs(new_offset - self.offset) < 0.15:
            return True
        self.log(f"LOOKAHEAD aligned offset={new_offset:.2f}s score={score:.2f} "
                 f"(viewer is {(avail - fetched_end) / SR:.1f}s behind the fetched audio)")
        self.offset = new_offset
        return True

    def split_cue(self, start, end, text):
        """Break long sentences into ~2-line pieces, timed by length."""
        if len(text) <= MAX_CUE_CHARS:
            return [(start, end, text)]
        # Even-sized pieces (no 2-word leftovers), preferring to break after punctuation.
        n = -(-len(text) // MAX_CUE_CHARS)
        target = len(text) / n
        words, pieces, cur = text.split(), [], ""
        for w in words:
            cur = f"{cur} {w}".strip()
            if len(pieces) < n - 1 and (len(cur) >= target or
                                        (len(cur) >= 0.6 * target and cur[-1] in ",.;:?!")):
                pieces.append(cur)
                cur = ""
        if cur:
            pieces.append(cur)
        if len(pieces) > 1 and any(len(p) > MAX_CUE_CHARS for p in pieces):
            pieces = [q for p in pieces for _, _, q in self.split_cue(0, 1, p)]
        total = sum(len(p) for p in pieces)
        out, t = [], start
        for p in pieces:
            d = (end - start) * len(p) / total
            out.append((t, t + d, p))
            t += d
        return out

    async def emit(self, cues):
        """cues: list of (fetched_start_s, fetched_end_s, text, speaker)."""
        self.pending.extend(cues)
        if self.offset is None or not self.pending:
            return
        out = [{"start": round(s + self.offset, 2), "end": round(e + self.offset, 2), "text": t, "speaker": spk}
               for s, e, t, spk in self.pending]
        self.pending = []
        await self.send({"type": "cues", "cues": out})

    # ---- main loop ---------------------------------------------------
    async def run(self):
        loop = asyncio.get_running_loop()
        try:
            await self.status("starting", "Fetching audio from YouTube…")
            try:
                stream, self.live = await loop.run_in_executor(None, resolve_stream, self.url)
            except Exception as e:
                self.log(f"LOOKAHEAD resolve failed: {e}")
                await self.status("failed", f"Couldn't fetch audio: {e}")
                return
            live_index, tpl, start_sq = -14, None, None
            if not self.live:
                self.offset = self.start
            else:
                try:
                    seg, head, tpl = await loop.run_in_executor(None, live_info, stream)
                except Exception as e:
                    self.log(f"LOOKAHEAD live playlist unreadable ({e}); using the last ~70 s only")
                    seg, head = 5.0, None
                if tpl is None or head is None:
                    tpl = None  # unknown layout: let ffmpeg read the playlist (last ~70 s)
                else:
                    # Where is the viewer, in pieces since the stream started? Prefer what the
                    # player says about the live edge; else YouTube's video time (seconds since
                    # the stream started); else assume near live.
                    edge_s = head * seg
                    if self.behind is not None and 0 <= self.behind <= edge_s + 60:
                        viewer_sq = head - self.behind / seg
                    elif 0 <= self.start <= edge_s + 60:
                        self.log(f"LOOKAHEAD player's behind-live ({self.behind}) unknown or impossible; using video time")
                        viewer_sq = self.start / seg
                    else:
                        self.log(f"LOOKAHEAD no usable position (behind={self.behind}, t={self.start}); assuming near live")
                        viewer_sq = head - 5
                    viewer_sq = min(max(viewer_sq, 0.0), float(head))
                    start_sq = max(0, math.floor(viewer_sq - LIVE_LEAD_IN_S / seg))
                    # Where in the fetched audio we expect the viewer to be (refined by matching).
                    self.expect = (time.time(), int((viewer_sq - start_sq) * seg * SR))
            self.fetcher = Fetcher(stream, self.live, self.start, live_index, tpl, start_sq,
                                   head if self.live else None)
            self.log(f"LOOKAHEAD start live={self.live} from={self.start:.1f}s behind={self.behind} "
                     f"piece={start_sq} {self.url}")
            last_status = 0.0
            while not self.closed:
                await asyncio.sleep(0.2)
                f = self.fetcher
                if f.error or (f.done and f.available() == 0):
                    await self.status("failed", f"Couldn't fetch audio: {f.error or 'no audio'}")
                    return
                if self.live and time.time() - self.last_align > (3 if self.offset is None else 30):
                    self.last_align = time.time()
                    ok = await loop.run_in_executor(None, self.align)
                    if ok is False and self.offset is None:
                        self.align_fails += 1
                        if self.align_fails >= SYNC_GIVE_UP:
                            await self.status("failed", "couldn't line up with the stream")
                            return

                avail = f.available()
                # Don't translate what the viewer has already passed (live start / small jumps).
                if self.offset is not None:
                    viewer = int((self.player_time() - self.offset) * SR)
                    if self.pos < viewer - 2 * SR:
                        self.pos = self.processed_to = min(viewer - 2 * SR, avail)
                        self.prompt = ""
                f.consumer_pos = self.pos
                if self.offset is not None:  # (before that we don't know what the viewer needs)
                    f.trim(self.pos - (60 if self.live else 10) * SR)
                # Live: short windows to get ahead quickly; once comfortably ahead (and with
                # plenty of audio, e.g. far behind live) the long windows translate better.
                short = self.live and (avail - self.pos < WINDOW_S * SR or self.ahead() < READY_AHEAD_S)
                window = LIVE_WINDOW_S if short else WINDOW_S

                if self.live and self.offset is None:
                    pass  # wait until we know where the viewer is
                elif self.ahead() > VOD_AHEAD_MAX_S:
                    pass  # plenty translated; wait for the viewer
                elif avail - self.pos >= window * SR or (f.done and avail > self.pos + SR // 2):
                    await self.translate_window(avail, window)

                if time.time() - last_status > 1.0:
                    last_status = time.time()
                    if self.offset is None:
                        await self.status("syncing", "Lining up with the stream…")
                    elif self.ahead() >= READY_AHEAD_S or self.finished():
                        await self.status("ready")
                    else:
                        await self.status("buffering", "Translating ahead…")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self.log(f"LOOKAHEAD crashed: {e!r}")
            try:
                await self.status("failed", str(e))
            except Exception:
                pass

    async def translate_window(self, avail, window):
        end = min(avail, self.pos + int(window * SR))
        final = self.fetcher.done and end >= avail
        audio = self.fetcher.get(self.pos, end)
        if self.trans_start is None:
            self.trans_start = self.pos
        t0 = time.monotonic()
        segs = await self.tr.segments(audio, self.repo, self.prompt[-200:])
        dt = time.monotonic() - t0
        win_len = len(audio) / SR
        keep = []
        next_pos = end
        for i, seg in enumerate(segs):
            # The last sentence may be cut off by the window edge: redo it next time.
            if not final and i == len(segs) - 1 and len(segs) > 1 and seg["end"] > win_len - 1.5:
                next_pos = self.pos + int(seg["start"] * SR)
                break
            keep.append(seg)
        cues = []
        for seg in keep:
            text = seg["text"].strip()
            if not text or not self.filters(seg):
                continue
            s_abs = self.pos / SR + seg["start"]
            e_abs = self.pos / SR + min(seg["end"], win_len)
            if e_abs - s_abs < 0.3:
                e_abs = s_abs + 0.3
            spk = None
            if self.speakers:
                a = self.fetcher.get(int(s_abs * SR), int(e_abs * SR))
                spk, _ = await self.speakers.assign(a)
            for s, e, piece in self.split_cue(s_abs, e_abs, text):
                cues.append((s, e, piece, spk))
            self.prompt += " " + text
        self.pos = max(next_pos, self.pos + SR)  # always make progress
        self.processed_to = self.pos
        self.log(f"LOOKAHEAD window {self.pos / SR:.1f}s ({win_len:.0f}s audio) "
                 f"in {dt:.1f}s -> {len(cues)} cues, ahead={self.ahead():.1f}s")
        await self.emit(cues)
