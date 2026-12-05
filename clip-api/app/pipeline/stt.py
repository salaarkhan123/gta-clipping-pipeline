"""Speech-to-text over a whole recording: the audio is extracted once, then a provider transcribes the file.

- `extract_audio` decodes the source's audio a single time into a 16 kHz mono WAV and, in the same pass, measures
  the loudness per second. The clip *pipeline* still takes `source_audio` as an optional argument (no extract
  inside `run_pipeline`). The Clip Maker *worker* always extracts once when the upload has audio, so levels,
  candidate windows, silence edits, and optional whole-file STT share that decode (research A2 / S3).
- `slice_wav` cuts a piece out of that WAV by seeking in the file: no ffmpeg, no second decode.
- A provider turns the whole WAV into a `Transcript` with absolute times. `LocalProvider` runs the local Whisper
  model over chunks that are cut at quiet points, several at once when the machine has the cores for it.
  `HostedWhisperProvider` sends the same chunks to a hosted Whisper behind the OpenAI-compatible
  `POST <base>/audio/transcriptions` and reads the word timings from its `verbose_json` reply.
"""
import logging
import random
import re
import time
import wave
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Protocol

import numpy as np

from .ff import SAFE_IN, Deadline, PipelineError, run
from .transcribe import Transcriber, Transcript

RATE = 16000
log = logging.getLogger("clipapi.stt")


@dataclass
class SourceAudio:
    """A recording's audio, decoded once: the WAV, and its loudness per second measured in the same pass."""
    path: Path
    levels: list[float]


def extract_audio(src: Path, dest: Path, deadline: Deadline | None = None) -> SourceAudio:
    """Write the source's audio to `dest` (16 kHz mono s16le WAV) and measure its RMS level in dB per second.
    One decode does both. The levels are the same measurement as signals.audio_rms_db.

    This costs more than measuring the levels alone (it writes about 115 MB per hour), so it is for callers
    that need the whole recording: a provider transcribing the file, or several passes over the audio."""
    res = run(["ffmpeg", "-hide_banner", "-nostats", "-y", *SAFE_IN, "-i", src, "-vn", "-filter_complex",
               "[0:a:0]asplit=2[w][m];"
               "[m]aresample=8000,asetnsamples=n=8000,astats=metadata=1:reset=1,"
               "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-[lv]",
               "-map", "[w]", "-ac", "1", "-ar", str(RATE), "-c:a", "pcm_s16le", dest,
               "-map", "[lv]", "-ac", "1", "-f", "null", "-"], deadline)
    vals = re.findall(r"RMS_level=(\S+)", res.stdout)
    return SourceAudio(dest, [max(-90.0, -90.0 if v in ("-inf", "inf", "nan") else float(v)) for v in vals])


def wav_duration(wav: Path) -> float:
    with wave.open(str(wav), "rb") as w:
        return w.getnframes() / w.getframerate()


def slice_wav(wav: Path, start: float, length: float, dest: Path) -> float:
    """Copy [start, start + length] of `wav` into `dest`. Returns the seconds actually written (the end is clipped)."""
    with wave.open(str(wav), "rb") as w:
        rate, total = w.getframerate(), w.getnframes()
        a = min(total, max(0, int(round(start * rate))))
        n = max(0, min(total - a, int(round(length * rate))))
        w.setpos(a)
        frames = w.readframes(n)
        with wave.open(str(dest), "wb") as out:
            out.setnchannels(w.getnchannels())
            out.setsampwidth(w.getsampwidth())
            out.setframerate(rate)
            out.writeframes(frames)
    return n / rate


def chunk_bounds(wav: Path, chunk_sec: float = 300.0, search: float = 15.0) -> list[tuple[float, float]]:
    """Split the recording into chunks of about `chunk_sec`, each cut moved to the quietest second within
    `search` seconds of the nominal cut, so a chunk rarely ends in the middle of a word."""
    total = wav_duration(wav)
    if total <= chunk_sec * 1.25:
        return [(0.0, total)]
    cuts, t = [0.0], chunk_sec
    with wave.open(str(wav), "rb") as w:
        rate = w.getframerate()
        while t < total - chunk_sec * 0.25:               # never leave a sliver as the last chunk
            lo = max(cuts[-1] + 1.0, t - search)
            w.setpos(int(lo * rate))
            x = np.frombuffer(w.readframes(int(min(2 * search, total - lo) * rate)), dtype=np.int16).astype(np.float32)
            step = rate // 10                                   # 0.1 s steps
            bins = len(x) // step
            if bins >= 10:
                energy = (x[: bins * step].reshape(bins, step) ** 2).mean(axis=1)
                second = np.convolve(energy, np.ones(10), mode="valid")      # every full second, sliding by 0.1 s
                cut = lo + (int(second.argmin()) + 5) * 0.1                  # the middle of the quietest one
            else:
                cut = t
            cuts.append(round(cut, 3))
            t = cut + chunk_sec
    cuts.append(total)
    return list(zip(cuts, cuts[1:]))


class TranscriptionProvider(Protocol):
    name: str

    def transcribe_file(self, wav: Path, work_dir: Path, deadline: Deadline | None = None,
                        on_progress: Callable[[int, int], None] | None = None) -> Transcript:
        """The whole recording as one Transcript, times in seconds from the start of the file."""


class LocalProvider:
    """The local Whisper model over the whole file, chunk by chunk. `parallel` chunks run at once: worth it only
    when the machine has cores to spare beyond one model's threads (see DEPLOY.md)."""
    name = "local"

    def __init__(self, transcriber: Transcriber, chunk_sec: float = 300.0, parallel: int = 1):
        self.transcriber, self.chunk_sec, self.parallel = transcriber, chunk_sec, max(1, parallel)

    @property
    def model(self) -> str:
        """The name what it transcribes is kept under (heard.model_of)."""
        from .heard import model_of
        return model_of(self.transcriber)

    def transcribe_file(self, wav: Path, work_dir: Path, deadline: Deadline | None = None,
                        on_progress: Callable[[int, int], None] | None = None) -> Transcript:
        bounds = chunk_bounds(wav, self.chunk_sec)
        done = [0]

        def one(item: tuple[int, tuple[float, float]]) -> Transcript:
            i, (a, b) = item
            if deadline:
                deadline.remaining()                       # raises once the job's time is up
            piece = work_dir / f"stt{i}.wav"
            slice_wav(wav, a, b - a, piece)
            try:
                part = self.transcriber.transcribe(piece)
            finally:
                piece.unlink(missing_ok=True)
            done[0] += 1
            if on_progress:
                on_progress(done[0], len(bounds))
            return shifted(part, a)

        with ThreadPoolExecutor(self.parallel) as pool:
            parts = list(pool.map(one, enumerate(bounds)))  # map keeps the chunks in order
        return joined(parts)


def shifted(t: Transcript, by: float) -> Transcript:
    """`t` with every time moved `by` seconds later."""
    return Transcript(words=[(round(s + by, 3), round(e + by, 3), w) for s, e, w in t.words],
                      segments=[(round(s + by, 3), round(e + by, 3), x) for s, e, x in t.segments],
                      turns=None if t.turns is None else [(round(s + by, 3), round(e + by, 3), x) for s, e, x in t.turns])


def joined(parts: list[Transcript]) -> Transcript:
    """Consecutive pieces as one transcript. Speakers only when every piece has them."""
    out = Transcript(turns=[] if parts and all(p.turns is not None for p in parts) else None)
    for p in parts:
        out.words += p.words
        out.segments += p.segments
        if out.turns is not None:
            out.turns += p.turns
    return out


def complete(heard, wav: Path, duration: float, stt, work_dir: Path, deadline: Deadline | None = None,
             on_progress: Callable[[int, int], None] | None = None) -> dict:
    """The whole recording's transcript (heard.doc_of shape), transcribing only what `heard` (heard.Heard) does not
    know yet with word timings; what is transcribed now is added to `heard`. With nothing known this is one
    `stt.transcribe_file` over the whole WAV, as before U1."""
    from .heard import doc_of
    known = heard.timed()
    if not known.pieces:
        t = stt.transcribe_file(wav, work_dir, deadline, on_progress)
        heard.add(0.0, duration + 1.0, stt.model, t)
        return doc_of(t, duration, stt.model)
    spans = known.gaps(0.0, duration, min_len=1.0)
    total, done = sum(b - a for a, b in spans) or 1.0, 0.0
    for i, (a, b) in enumerate(spans):
        piece = work_dir / f"gap{i}.wav"
        slice_wav(wav, a, b - a, piece)
        try:
            t = shifted(stt.transcribe_file(piece, work_dir, deadline), a)
        finally:
            piece.unlink(missing_ok=True)
        heard.add(a, b, stt.model, t)
        known.add(a, b, stt.model, t)
        done += b - a
        if on_progress:
            on_progress(int(1000 * done / total), 1000)
    models = {p.model for p in known.pieces}
    return doc_of(known.text(0.0, duration + 1.0), duration, models.pop() if len(models) == 1 else "mixed")


HOSTED = "whisper_api"
HOSTED_PREFIX = "api:"              # the name hosted pieces are kept under: "api:<model>" (heard.model_of shape)
HOSTED_MAX_CHUNK_SEC = 600.0        # 16 kHz mono 16-bit WAV: 19.2 MB, under the 25 MB upload limit hosts apply
HOSTED_TIMEOUT_SEC = 120.0          # one request, end to end
HOSTED_TRIES = 3                    # per chunk: 429, 5xx and network errors are tried again; other 4xx are not
# Whisper's own rule for "this segment is not speech" (no_speech_threshold and logprob_threshold): a hosted reply
# carries both numbers per segment, so text made up over gunfire or music is dropped the way the local model drops it.
NO_SPEECH_PROB, LOW_LOGPROB = 0.6, -1.0
UNAVAILABLE = "Transcription is temporarily unavailable. Please try again shortly."     # what a user is shown
_sleep = time.sleep                 # the wait between tries (a seam for tests)


def _http():
    """The HTTP client the hosted provider uploads with. A seam for tests (they never use the network)."""
    import httpx
    return httpx.Client()


@dataclass(frozen=True)
class HostedApi:
    """Where the hosted Whisper lives. `url` is the API base (it ends before /audio/transcriptions)."""
    url: str
    key: str
    model: str
    parallel: int = 4

    def problems(self) -> list[str]:
        """What is missing or unusable, in the settings' names (TRANSCRIPTION_API_*). The key is never shown."""
        out = []
        if not self.url.lower().startswith("https://"):
            out.append("TRANSCRIPTION_API_URL must be an https URL (the API base, e.g. https://host/openai/v1)")
        if not self.key:
            out.append("TRANSCRIPTION_API_KEY is not set")
        if not self.model:
            out.append("TRANSCRIPTION_API_MODEL is not set")
        return out


def parse_hosted(reply: dict, length: float) -> Transcript:
    """A `verbose_json` transcription reply as a Transcript, times inside [0, length].

    Word timings are required: text without them is refused (captions and cuts are never timed by guessing).
    A reply with no text at all is silence: an empty transcript."""
    def span(row) -> tuple[float, float] | None:
        try:
            a, b = float(row["start"]), float(row["end"])
        except (KeyError, TypeError, ValueError):
            return None
        a, b = max(0.0, min(a, length)), max(0.0, min(b, length))
        return (round(a, 3), round(max(a, b), 3))

    segments, dropped = [], []
    for seg in reply.get("segments") or []:
        at, text = span(seg), str(seg.get("text") or "").strip()
        if at is None or not text:
            continue
        try:
            silent = float(seg.get("no_speech_prob", 0.0)) > NO_SPEECH_PROB and float(seg.get("avg_logprob", 0.0)) < LOW_LOGPROB
        except (TypeError, ValueError):
            silent = False
        (dropped if silent else segments).append((at[0], at[1], text))
    words = []
    for row in reply.get("words") or []:
        at, word = span(row), str(row.get("word") or "").strip()
        if at is None or not word:
            continue
        middle = (at[0] + at[1]) / 2
        if any(a <= middle <= b for a, b, _ in dropped):
            continue                                    # a word of a segment that was not speech
        words.append((at[0], at[1], word))
    if not words and (segments or (not dropped and str(reply.get("text") or "").strip())):
        # The operator's to fix: a model without timestamp_granularities=word (DEPLOY.md, "Hosted transcription").
        log.error("hosted transcription returned text without word timings")
        raise PipelineError("transcription_failed", UNAVAILABLE)
    if words and not segments:                          # a host that returns words only: one segment over them
        segments = [(words[0][0], words[-1][1], " ".join(w for _, _, w in words))]
    return Transcript(words=words, segments=segments)


class HostedWhisperProvider:
    """A hosted Whisper model behind the OpenAI-compatible transcription endpoint. The recording is cut into the
    same quiet-point chunks as the local provider; each is uploaded as a 16 kHz mono WAV, several at once.

    Nothing about a request is logged but its status: never the key, the audio or the text."""
    name = HOSTED

    def __init__(self, api: HostedApi, language: str | None = None, chunk_sec: float = 300.0, client=None):
        self.api, self.language = api, language
        self.chunk_sec = max(60.0, min(float(chunk_sec), HOSTED_MAX_CHUNK_SEC))
        self._client = client

    @property
    def model(self) -> str:
        """The name what it transcribes is kept under (every piece has word timings)."""
        return HOSTED_PREFIX + self.api.model

    def _post(self, client, piece: Path, deadline: Deadline | None) -> dict:
        data = {"model": self.api.model, "response_format": "verbose_json", "temperature": "0",
                "timestamp_granularities[]": ["word", "segment"]}
        if self.language:
            data["language"] = self.language
        last = "no answer"
        for attempt in range(HOSTED_TRIES):
            left = deadline.remaining(HOSTED_TIMEOUT_SEC) if deadline else HOSTED_TIMEOUT_SEC   # raises when time is up
            try:
                with open(piece, "rb") as fh:
                    resp = client.post(self.api.url.rstrip("/") + "/audio/transcriptions", data=data,
                                       files={"file": (piece.name, fh, "audio/wav")},
                                       headers={"Authorization": f"Bearer {self.api.key}"}, timeout=max(1.0, left))
            except Exception as e:                      # httpx.HTTPError and friends: the network, or a timeout
                last = type(e).__name__
            else:
                if resp.status_code == 200:
                    try:
                        reply = resp.json()
                    except ValueError:
                        reply = None
                    if isinstance(reply, dict):
                        return reply
                    last = "an unreadable reply"
                elif resp.status_code == 429 or resp.status_code >= 500:
                    last = f"HTTP {resp.status_code}"
                else:                                   # a bad key, model or request: trying again changes nothing
                    log.error("hosted transcription refused the request: HTTP %s (check TRANSCRIPTION_API_*)",
                              resp.status_code)
                    raise PipelineError("transcription_failed", UNAVAILABLE)
            if attempt + 1 < HOSTED_TRIES:
                _sleep(min(8.0, 1.5 * 2 ** attempt) + random.random() * 0.5)
        log.error("hosted transcription gave up after %s tries: %s", HOSTED_TRIES, last)
        raise PipelineError("transcription_failed", UNAVAILABLE)

    def transcribe_file(self, wav: Path, work_dir: Path, deadline: Deadline | None = None,
                        on_progress: Callable[[int, int], None] | None = None) -> Transcript:
        bounds = chunk_bounds(wav, self.chunk_sec)
        done = [0]
        client = self._client or _http()

        def one(item: tuple[int, tuple[float, float]]) -> Transcript:
            i, (a, b) = item
            if deadline:
                deadline.remaining()                       # raises once the job's time is up
            piece = work_dir / f"stt-api{i}.wav"
            length = slice_wav(wav, a, b - a, piece)
            try:
                part = parse_hosted(self._post(client, piece, deadline), length) if length > 0 else Transcript()
            finally:
                piece.unlink(missing_ok=True)
            done[0] += 1
            if on_progress:
                on_progress(done[0], len(bounds))
            return shifted(part, a)

        try:
            with ThreadPoolExecutor(max(1, self.api.parallel)) as pool:
                parts = list(pool.map(one, enumerate(bounds)))  # map keeps the chunks in order
        finally:
            if self._client is None:
                client.close()
        return joined(parts)


PROVIDERS = ("local", HOSTED)


def provider_for(name: str, transcriber: Transcriber | None, chunk_sec: float = 300.0, parallel: int = 1,
                 api: HostedApi | None = None):
    """The configured provider, or None when there is nothing to transcribe with.

    `api` is where the hosted provider lives (worker: from the TRANSCRIPTION_API_* settings). The hosted provider
    transcribes in the language of `transcriber` (the job's local transcriber, already switched to the spoken
    language), and like the local one it is only handed out when the server transcribes at all."""
    if name not in PROVIDERS:
        raise PipelineError("transcription_unavailable",
                            f"Transcription provider '{name}' is not available on this server (available: {', '.join(PROVIDERS)}).")
    if name == HOSTED:
        problems = api.problems() if api is not None else ["TRANSCRIPTION_API_URL, _KEY and _MODEL are not set"]
        if problems:
            raise PipelineError("transcription_unavailable",
                                "Transcription provider 'whisper_api' is not configured: " + "; ".join(problems) + ".")
        if transcriber is None:
            return None
        return HostedWhisperProvider(api, getattr(transcriber, "language", None), chunk_sec)
    return LocalProvider(transcriber, chunk_sec, parallel) if transcriber is not None else None
