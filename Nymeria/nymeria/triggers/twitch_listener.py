"""Live-stream listener for the Twitch bot: broadcast audio to ``[STREAM]`` lines.

The bot (``twitch_bot.py``) only ever sees chat. This module lets it hear the
broadcast too: it pulls Twitch's ``audio_only`` HLS rendition through
streamlink, decodes it with PyAV to 16 kHz mono PCM, cuts the PCM into fixed
windows, drops the silent ones, and sends each voiced window to the
platform's STT service (``core/voice.py::get_stt_service``). Every transcript
comes back to the bot through a callback stamped with the window's start
time, and the bot buffers it as a ``[STREAM]`` line in the same ring buffer
its chat lines live in, so the agent reads chat and speech as one timeline.

Two halves, deliberately split so the core is testable without either
dependency:

- ``StreamListener`` is the SDK-free core (windowing, the energy gate, WAV
  packaging, the hallucination filter, the fault policy). Its audio source is
  anything with an ``open()`` returning an async iterator of PCM chunks and
  its transcriber is any ``SupportsTranscribe``.
- ``StreamlinkAudioSource`` is the production source. streamlink and av are
  imported lazily inside it, so the bot process never loads them unless
  listening is on, and a lean install reports ``ListenerUnavailable`` naming
  the extra instead of failing at import time.

Timestamps: a window is stamped with the wall-clock time its first byte
arrived, which is when those words reached this process; the broadcast
itself runs several seconds behind the streamer's microphone (Twitch's own
delay plus HLS segmenting), so a ``[STREAM]`` line reads a little later than
the moment it was said. Chat reacting to a line therefore usually follows it
in the buffer, which is the order the agent wants.

Speaker labels (``diarize=True``, opt-in): each window goes to the
provider's diarizing endpoint instead (``SupportsDiarize``) and comes back
as segments with a speaker label. Consecutive segments of one speaker merge
into a turn and each turn becomes its own line, ``Silk: ...`` for a voice
that matched a configured reference clip, ``Speaker A: ...`` for one that did
not. The provider assigns those letters per request, so they mean nothing
across windows; the bot's prompt header says so. A crosstalk window the
provider labels word by word collapses into one line (MAX_TURNS_PER_WINDOW).

Trust: a transcript is untrusted input exactly like chat. Anything audible
on the broadcast (game audio, a clip the streamer is watching, anyone in the
room) lands in it, and a speaker name is a voice match, not proof (a
recording of the voice matches too). The prompt composers fence it as data;
whether the streamer's spoken words carry authority is the thread prompt's
call, never this module's.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import io
import logging
import math
import re
import sys
import threading
import time
import wave
from array import array
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    List,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    Union,
    cast,
)

from ..core.voice import KnownSpeaker, SpeechSegment, SupportsDiarize

logger = logging.getLogger(__name__)

#: PCM format every audio source must deliver: 16 kHz, mono, signed 16-bit.
SAMPLE_RATE = 16_000
SAMPLE_WIDTH = 2
CHANNELS = 1
BYTES_PER_SECOND = SAMPLE_RATE * SAMPLE_WIDTH * CHANNELS

#: Energy gate: a window is transcribed only when at least VOICED_FRACTION_MIN
#: of its FRAME_MS frames have an RMS above ENERGY_FLOOR_RMS (int16 units;
#: 300 is roughly -41 dBFS, well under quiet speech and well over mic hiss).
#: Dead air, "be right back" screens and ad gaps never reach the provider.
FRAME_MS = 100
ENERGY_FLOOR_RMS = 300
VOICED_FRACTION_MIN = 0.15

#: Window length bounds (settings enforce the same; these guard direct use).
WINDOW_SECONDS_MIN = 5
WINDOW_SECONDS_MAX = 30
DEFAULT_WINDOW_SECONDS = 12

#: Fault policy. A failed audio source restarts after SOURCE_BACKOFF_INITIAL
#: seconds, doubling per failure to SOURCE_BACKOFF_MAX; a completed window
#: resets it. STT failures drop their window; STT_FAILURE_LIMIT consecutive
#: failures pause transcription for STT_PAUSE_SECONDS (a dead provider must
#: not burn a request per window).
SOURCE_BACKOFF_INITIAL = 5.0
SOURCE_BACKOFF_MAX = 60.0
STT_FAILURE_LIMIT = 5
STT_PAUSE_SECONDS = 60.0

#: Whisper-family models emit these on silence or music; a window whose whole
#: transcript is one of them (case-insensitive, trailing punctuation ignored)
#: is dropped. Kept small on purpose: every entry is a phrase a streamer can
#: also really say, and a false drop costs one window.
HALLUCINATION_PHRASES = frozenset(
    {
        "thank you",
        "thank you very much",
        "thanks for watching",
        "thank you for watching",
        "thanks for listening",
        "subtitles by the amara.org community",
        "like and subscribe",
        "please subscribe",
        "you",
        "bye",
        "music",
        "blank_audio",
        "silence",
    }
)

_WHITESPACE = re.compile(r"\s+")
#: A transcript that is nothing but bracketed sound tags: "[Music]", "(laughs)".
_ONLY_BRACKETED = re.compile(r"^[\[\(][^\]\)]*[\]\)]$")

#: Speaker labels. OpenAI takes at most four reference clips, 2 to 10 s each.
MAX_KNOWN_SPEAKERS = 4
REFERENCE_SECONDS_MIN = 2.0
REFERENCE_SECONDS_MAX = 10.0
#: A window whose speaker turns exceed this collapses into ONE line with the
#: labels inline. Measured 2026-10-12 on a real stream: heavy crosstalk comes
#: back labelled word by word ("A: I | B: I | A: don't ..."), which as one
#: line per turn would flood the buffer and the pulse's message count.
MAX_TURNS_PER_WINDOW = 4
#: The diarizing model each provider defaults to when TWITCH_LISTEN_DIARIZE is
#: on and TWITCH_LISTEN_STT_MODEL is unset (a provider absent here has none).
DIARIZE_MODEL_DEFAULTS = {"openai": "gpt-4o-transcribe-diarize"}
#: How a provider label that is neither a configured name nor a letter renders:
#: the provider's string never reaches the line raw.
UNKNOWN_SPEAKER_LABEL = "Speaker ?"
#: Configured speaker names: short and plain, because a name is rendered as the
#: line's "Name:" prefix (no colon, bracket, or line break can ride in). ``\w``
#: is Unicode-aware, so "Zoë" is a name; matched with fullmatch, never ``$``
#: (which also accepts a trailing newline).
_SPEAKER_NAME = re.compile(r"\w[\w .-]{0,31}")
_PROVIDER_LETTER = re.compile(r"[^\W\d_]")
#: HTTP statuses that mean the provider refused the speaker-labelled request
#: SHAPE (unsupported response_format or model, or a validation error), as
#: opposed to auth (401/403), rate limits (429), or an outage (5xx). On one of
#: these the listener drops to plain transcription for good rather than going
#: deaf in failure-pause cycles.
DIARIZE_REJECTED_STATUSES = frozenset({400, 404, 422})


@dataclass(frozen=True)
class TranscriptLine:
    """One ``[STREAM]`` line's worth of transcript.

    ``text`` is only what was said (the bot's name wake scans it, so a
    speaker label can never wake the bot); ``display`` is the line body the
    buffer renders, label prefixed in diarize mode; ``labelled`` marks a line
    carrying speaker labels, which the prompt header then explains.
    """

    text: str
    start: datetime
    display: str
    labelled: bool = False


@dataclass(frozen=True)
class SpeakerTurn:
    """Consecutive same-speaker segments of one window, merged."""

    label: Optional[str]  # rendered label; None for an unlabelled transcript
    text: str
    offset: float  # seconds from the window's start


TranscriptCallback = Callable[[TranscriptLine], Union[None, Awaitable[None]]]


class ListenerUnavailable(RuntimeError):
    """The listener's optional dependencies are not installed."""


class SupportsTranscribe(Protocol):
    async def transcribe(
        self, audio_bytes: bytes, filename: str, content_type: str = "audio/wav"
    ) -> str: ...


class AudioSource(Protocol):
    """A (re)openable source of PCM chunks in the module's sample format."""

    def open(self) -> AsyncIterator[bytes]: ...


# =============================================================================
# Pure helpers (no I/O)
# =============================================================================


def voiced_fraction(pcm: bytes) -> float:
    """Share of FRAME_MS frames whose RMS clears the energy floor.

    Pure Python over ``array('h')`` on purpose: numpy is not a declared
    dependency of the bot image, and a 12 s window is 192k samples, a few
    tens of milliseconds of arithmetic.
    """
    samples = array("h")
    usable = len(pcm) - (len(pcm) % SAMPLE_WIDTH)
    if usable <= 0:
        return 0.0
    samples.frombytes(pcm[:usable])
    frame = SAMPLE_RATE * FRAME_MS // 1000
    frames = len(samples) // frame
    if frames == 0:
        return 0.0
    floor_sq = ENERGY_FLOOR_RMS * ENERGY_FLOOR_RMS * frame
    voiced = 0
    for i in range(frames):
        seg = samples[i * frame : (i + 1) * frame]
        energy = 0
        for x in seg:
            energy += x * x
        if energy > floor_sq:
            voiced += 1
    return voiced / frames


def is_voiced(pcm: bytes) -> bool:
    return voiced_fraction(pcm) >= VOICED_FRACTION_MIN


def pcm_to_wav(pcm: bytes) -> bytes:
    """Wrap raw PCM as a WAV file (the container every STT provider accepts)."""
    if sys.byteorder == "big":  # pragma: no cover - WAV is little-endian
        swapped = array("h")
        swapped.frombytes(pcm[: len(pcm) - len(pcm) % SAMPLE_WIDTH])
        swapped.byteswap()
        pcm = swapped.tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(CHANNELS)
        wav.setsampwidth(SAMPLE_WIDTH)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)
    return buf.getvalue()


def clean_transcript(text: Optional[str]) -> str:
    """Collapse whitespace and drop empty or hallucinated transcripts."""
    collapsed = _WHITESPACE.sub(" ", text or "").strip()
    if not collapsed:
        return ""
    if _ONLY_BRACKETED.match(collapsed):
        return ""
    key = collapsed.lower().strip(" .!?,♪")
    if key in HALLUCINATION_PHRASES:
        return ""
    return collapsed


# =============================================================================
# Speaker labels (pure)
# =============================================================================


def resolve_listener_model(
    provider: str, listen_model: Optional[str], diarize: bool
) -> Tuple[Optional[str], bool, Optional[str]]:
    """The listener's STT model override, whether diarize mode is on, and a
    warning when the requested labels cannot be had.

    An explicit TWITCH_LISTEN_STT_MODEL wins and is trusted (a model that
    cannot diarize makes the provider reject each window, which the fault
    policy reports). Without one, diarize mode needs the provider's default
    diarizing model; a provider with none transcribes without labels rather
    than going deaf.
    """
    model = (listen_model or "").strip() or None
    if model or not diarize or provider == "none":
        # "none": no STT at all, which run.py already warns about.
        return model, diarize and provider != "none", None
    default = DIARIZE_MODEL_DEFAULTS.get(provider)
    if default:
        return default, True, None
    return None, False, (
        f"TWITCH_LISTEN_DIARIZE is on but STT provider {provider!r} has no default "
        "speaker-labelling model; set TWITCH_LISTEN_STT_MODEL to one. Transcribing "
        "without speaker labels."
    )


def _speaker_name_problem(name: str) -> Optional[str]:
    if not _SPEAKER_NAME.fullmatch(name):
        return "names use letters, digits, spaces, '.', '_' and '-' (up to 32 characters)"
    if len(name) == 1:
        return "a single letter would read as the provider's own per-window letters"
    if name.lower().split()[0] == "speaker":
        return "'Speaker ...' is how unnamed voices are labelled"
    return None


def wav_seconds(audio: bytes) -> float:
    """Duration of a WAV file; raises ``wave.Error``/``EOFError`` when it is not one."""
    with wave.open(io.BytesIO(audio), "rb") as wav:
        rate = wav.getframerate()
        if rate <= 0:
            raise wave.Error("zero sample rate")
        return wav.getnframes() / rate


def load_known_speakers(spec: Optional[str]) -> Tuple[List[KnownSpeaker], List[str]]:
    """Parse TWITCH_LISTEN_SPEAKERS (``Name=/path/clip.wav``, comma-separated).

    Returns the usable speakers and one warning per skipped entry. A bad
    entry never costs the others or the transcript: with none usable the
    listener still labels voices, just without names. Clips must be WAV
    (checked with the stdlib, no decoder needed) and 2 to 10 seconds of that
    person alone; at most MAX_KNOWN_SPEAKERS are used.
    """
    speakers: List[KnownSpeaker] = []
    warnings: List[str] = []
    seen: set[str] = set()
    for entry in (spec or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        name, sep, path = entry.partition("=")
        name, path = name.strip(), path.strip()
        if not sep or not name or not path:
            warnings.append(f"speaker entry {entry!r} is not Name=/path/to/clip.wav; skipped")
            continue
        problem = _speaker_name_problem(name)
        if problem:
            warnings.append(f"speaker {name!r}: {problem}; skipped")
            continue
        if name.lower() in seen:
            warnings.append(f"speaker {name!r} is listed twice; the later entry is skipped")
            continue
        if len(speakers) >= MAX_KNOWN_SPEAKERS:
            warnings.append(
                f"speaker {name!r}: at most {MAX_KNOWN_SPEAKERS} speakers can be named; skipped"
            )
            continue
        try:
            audio = Path(path).read_bytes()
        except OSError as e:
            warnings.append(f"speaker {name!r}: cannot read {path} ({e.strerror or e}); skipped")
            continue
        try:
            seconds = wav_seconds(audio)
        except (wave.Error, EOFError) as e:
            # The stdlib reads plain PCM WAV only (3.11 refuses the
            # WAVE_FORMAT_EXTENSIBLE header many editors write for 24-bit).
            warnings.append(
                f"speaker {name!r}: {path} is not a readable 16-bit PCM WAV ({e or 'truncated'}); skipped"
            )
            continue
        if not REFERENCE_SECONDS_MIN <= seconds <= REFERENCE_SECONDS_MAX:
            warnings.append(
                f"speaker {name!r}: {path} is {seconds:.1f}s long, needs "
                f"{REFERENCE_SECONDS_MIN:g} to {REFERENCE_SECONDS_MAX:g}s; skipped"
            )
            continue
        seen.add(name.lower())
        speakers.append(KnownSpeaker(name=name, audio=audio))
    return speakers, warnings


def speaker_label(raw: str, known_names: Collection[str]) -> str:
    """Render a provider speaker label for a line prefix.

    A configured name comes back in its configured spelling, a per-request
    letter as ``Speaker <LETTER>``, anything else as UNKNOWN_SPEAKER_LABEL:
    the provider's string is never rendered raw, so it cannot forge a line.
    """
    raw = (raw or "").strip()
    for name in known_names:
        if raw.lower() == name.lower():
            return name
    if _PROVIDER_LETTER.fullmatch(raw):
        return f"Speaker {raw.upper()}"
    return UNKNOWN_SPEAKER_LABEL


def _merge_turns(turns: List[SpeakerTurn]) -> List[SpeakerTurn]:
    merged: List[SpeakerTurn] = []
    for turn in turns:
        if merged and merged[-1].label == turn.label:
            prev = merged[-1]
            merged[-1] = SpeakerTurn(prev.label, f"{prev.text} {turn.text}", prev.offset)
        else:
            merged.append(turn)
    return merged


def speaker_turns(
    segments: Sequence[SpeechSegment], known_names: Collection[str], *, window_seconds: float
) -> List[SpeakerTurn]:
    """A window's segments as speaker turns.

    Consecutive segments with one label merge (the turn starts at the
    first's offset, clamped into the window; a missing offset is the window
    start). Each turn then passes the hallucination filter whole, and turns
    a dropped one leaves adjacent with the same label merge again. A segment
    without a label (a response that carried only text) stays unlabelled.
    """
    raw: List[SpeakerTurn] = []
    for seg in segments:
        label = speaker_label(seg.speaker, known_names) if seg.speaker else None
        offset = seg.start if seg.start is not None and math.isfinite(seg.start) else 0.0
        offset = max(0.0, min(offset, float(window_seconds)))
        raw.append(SpeakerTurn(label, seg.text, offset))
    cleaned = []
    for turn in _merge_turns(raw):
        text = clean_transcript(turn.text)
        if text:
            cleaned.append(SpeakerTurn(turn.label, text, turn.offset))
    return _merge_turns(cleaned)


def _turn_display(turn: SpeakerTurn) -> str:
    return f"{turn.label}: {turn.text}" if turn.label else turn.text


def transcript_lines(
    turns: Sequence[SpeakerTurn], start: datetime, *, max_turns: int = MAX_TURNS_PER_WINDOW
) -> List[TranscriptLine]:
    """One line per turn, stamped at the window start plus the turn's offset;
    more than ``max_turns`` turns collapse into one line with inline labels,
    stamped at the first turn."""
    if not turns:
        return []
    if len(turns) > max_turns:
        return [
            TranscriptLine(
                text=" ".join(t.text for t in turns),
                start=start + timedelta(seconds=turns[0].offset),
                display=" / ".join(_turn_display(t) for t in turns),
                labelled=any(t.label for t in turns),
            )
        ]
    return [
        TranscriptLine(
            text=t.text,
            start=start + timedelta(seconds=t.offset),
            display=_turn_display(t),
            labelled=t.label is not None,
        )
        for t in turns
    ]


# =============================================================================
# Listener core
# =============================================================================


class StreamListener:
    """Windows an audio source, gates silence, transcribes, and calls back.

    ``start()`` runs the loop as a background task; ``stop()`` cancels it and
    waits, after which no callback fires. ``state`` is one of ``off`` (not
    running), ``starting`` (opening the source), ``live`` (audio flowing),
    ``backoff`` (source failed, waiting to reopen), ``stt_paused`` (audio
    flowing but transcription paused after repeated provider failures), or
    ``error`` (the source is unavailable for good, dependencies missing).

    ``diarize`` switches every window to speaker-labelled segments (the
    transcriber must then be a ``SupportsDiarize``), naming the
    ``known_speakers`` whose reference clips match. ``on_transcript``
    receives one ``TranscriptLine`` per line.

    ``now``, ``monotonic`` and ``sleep`` are injectable for tests.
    """

    @property
    def diarize(self) -> bool:
        return self._diarizer is not None

    def __init__(
        self,
        audio_source: AudioSource,
        transcriber: SupportsTranscribe,
        on_transcript: TranscriptCallback,
        *,
        window_seconds: int = DEFAULT_WINDOW_SECONDS,
        diarize: bool = False,
        known_speakers: Sequence[KnownSpeaker] = (),
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        if diarize and not isinstance(transcriber, SupportsDiarize):
            raise TypeError("diarize=True needs a transcriber with transcribe_segments()")
        self._source = audio_source
        self._transcriber = transcriber
        self._diarizer: Optional[SupportsDiarize] = (
            cast(SupportsDiarize, transcriber) if diarize else None
        )
        self._known_speakers = tuple(known_speakers) if diarize else ()
        self.speaker_names: Tuple[str, ...] = tuple(s.name for s in self._known_speakers)
        #: Problems found while running (a refused diarized request), for the
        #: bot's heartbeat; configuration problems are the bot's own list.
        self.warnings: List[str] = []
        self._on_transcript = on_transcript
        self._window_seconds = max(WINDOW_SECONDS_MIN, min(WINDOW_SECONDS_MAX, int(window_seconds)))
        self._window_bytes = self._window_seconds * BYTES_PER_SECOND
        self._now = now
        self._monotonic = monotonic
        self._sleep = sleep

        self.state = "off"
        self.error: Optional[str] = None
        self.windows_seen = 0
        self.windows_transcribed = 0
        self.windows_silent = 0
        self.stt_failures_total = 0
        self.last_transcript_at: Optional[datetime] = None

        self._task: Optional[asyncio.Task] = None
        self._pending = bytearray()
        self._window_start: Optional[datetime] = None
        self._stt_failure_streak = 0
        self._stt_paused_until: Optional[float] = None

    # --- lifecycle ---------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.running:
            return
        self.error = None
        self.state = "starting"  # before the task's first step, so status reads true at once
        self._task = asyncio.create_task(self._run(), name="twitch-stream-listener")

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass  # cancellation on stop is the expected outcome
            except Exception:
                logger.debug("Stream listener task ended with an error on stop", exc_info=True)
        self.state = "off"
        self._pending.clear()
        self._window_start = None

    async def _run(self) -> None:
        backoff = SOURCE_BACKOFF_INITIAL
        while True:
            self.state = "starting"
            failure: Optional[BaseException] = None
            try:
                async for chunk in self._source.open():
                    if self.state != "live" and self._stt_paused_until is None:
                        self.state = "live"
                    completed = await self._ingest(chunk)
                    if completed:
                        backoff = SOURCE_BACKOFF_INITIAL
                await self._flush_partial()
                logger.info("Stream audio ended; reopening in %.0fs", backoff)
            except asyncio.CancelledError:
                raise
            except ListenerUnavailable as e:
                self.state = "error"
                self.error = str(e)
                logger.error("Stream listener unavailable: %s", e)
                return
            except Exception as e:  # source or decode failure: reopen with backoff
                failure = e
                logger.warning("Stream audio source failed (%s); reopening in %.0fs", e, backoff)
            self._pending.clear()
            self._window_start = None
            self.state = "backoff"
            self.error = str(failure) if failure else None
            await self._sleep(backoff)
            backoff = min(backoff * 2, SOURCE_BACKOFF_MAX)

    # --- windowing ---------------------------------------------------------

    async def _ingest(self, chunk: bytes) -> bool:
        """Append a chunk; process every full window it completes.

        Returns True when at least one window completed (the source is
        healthy enough to reset its backoff).
        """
        if not chunk:
            return False
        if self._window_start is None:
            self._window_start = self._now()
        self._pending += chunk
        completed = False
        while len(self._pending) >= self._window_bytes:
            pcm = bytes(self._pending[: self._window_bytes])
            del self._pending[: self._window_bytes]
            start = self._window_start
            assert start is not None
            self._window_start = self._now() if self._pending else None
            await self._process_window(pcm, start)
            completed = True
        return completed

    async def _flush_partial(self) -> None:
        """Transcribe a partial window at stream end when it is long enough
        to carry words (half a window); a shorter tail is dropped."""
        if len(self._pending) >= self._window_bytes // 2 and self._window_start is not None:
            pcm = bytes(self._pending)
            start = self._window_start
            self._pending.clear()
            self._window_start = None
            await self._process_window(pcm, start)

    async def _process_window(self, pcm: bytes, start: datetime) -> None:
        self.windows_seen += 1
        if self._stt_paused_until is not None:
            if self._monotonic() < self._stt_paused_until:
                return
            self._stt_paused_until = None
            self.state = "live"
            logger.info("Stream transcription resumed after the pause")
        if not is_voiced(pcm):
            self.windows_silent += 1
            return
        wav = pcm_to_wav(pcm)
        segments: List[SpeechSegment] = []
        raw = ""
        try:
            if self._diarizer is not None:
                try:
                    segments = await self._diarizer.transcribe_segments(
                        wav, "window.wav", "audio/wav", known_speakers=self._known_speakers
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    if getattr(e, "status_code", None) not in DIARIZE_REJECTED_STATUSES:
                        raise
                    self._stop_diarizing(e)  # then this same window, plain
            if self._diarizer is None:
                raw = await self._transcriber.transcribe(wav, "window.wav", "audio/wav")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._note_stt_failure(e)
            return
        self._stt_failure_streak = 0
        if self._diarizer is not None:
            turns = speaker_turns(
                segments, self.speaker_names, window_seconds=len(pcm) / BYTES_PER_SECOND
            )
            lines = transcript_lines(turns, start)
        else:
            text = clean_transcript(raw)
            lines = [TranscriptLine(text=text, start=start, display=text)] if text else []
        if not lines:
            return
        self.windows_transcribed += 1
        self.last_transcript_at = start
        for line in lines:
            try:
                result = self._on_transcript(line)
                if inspect.isawaitable(result):
                    await result
            except asyncio.CancelledError:
                raise
            except Exception:
                # The consumer's problem, not the audio source's: never tear
                # the HLS session down for it, nor drop the window's other lines.
                logger.error("Stream transcript callback failed", exc_info=True)

    def _stop_diarizing(self, error: BaseException) -> None:
        """The provider refused the speaker-labelled request shape (a model or
        endpoint that cannot diarize): transcribe plain from now on. Permanent
        for this listener; a bot restart retries labels."""
        self._diarizer = None
        self._known_speakers = ()
        self.speaker_names = ()
        warning = (
            f"the STT provider refused a speaker-labelled request ({error}); "
            "transcribing without speaker labels until the bot restarts"
        )
        self.warnings.append(warning)
        logger.error("Stream listener: %s", warning)

    def _note_stt_failure(self, error: BaseException) -> None:
        self._stt_failure_streak += 1
        self.stt_failures_total += 1
        logger.warning(
            "Stream transcription failed (%d in a row): %s", self._stt_failure_streak, error
        )
        if self._stt_failure_streak >= STT_FAILURE_LIMIT:
            self._stt_failure_streak = 0
            self._stt_paused_until = self._monotonic() + STT_PAUSE_SECONDS
            self.state = "stt_paused"
            self.error = f"transcription paused {STT_PAUSE_SECONDS:.0f}s after repeated failures: {error}"
            logger.error(
                "Stream transcription paused for %.0fs after %d consecutive failures",
                STT_PAUSE_SECONDS,
                STT_FAILURE_LIMIT,
            )


# =============================================================================
# Production audio source: streamlink + PyAV
# =============================================================================


def _import_deps() -> tuple[Any, Any]:
    """Import streamlink and av, or raise ListenerUnavailable naming the extra."""
    try:
        import av
        import streamlink
    except ImportError as e:
        raise ListenerUnavailable(
            "stream listening needs streamlink and av: pip install 'nymeriaos[twitch]'"
        ) from e
    return streamlink, av


def check_available() -> None:
    """Raise ListenerUnavailable when the production source cannot run."""
    _import_deps()


#: streamlink stream name for Twitch's audio-only rendition, plus the fallback
#: order when a channel does not offer it (rare; the lowest video rendition
#: still carries the audio track and PyAV decodes only that).
_PREFERRED_STREAMS = ("audio_only", "160p", "worst")

#: PCM handed to the loop in this many seconds per chunk; the queue holds
#: QUEUE_SECONDS of them before new audio is dropped (a stalled consumer must
#: not back the HLS reader up into a reconnect).
CHUNK_SECONDS = 0.5
QUEUE_SECONDS = 60


class _ReadableStream:
    """The file-object face PyAV wants over streamlink's stream reader.

    streamlink's ``StreamIO`` has ``read()`` but inherits ``io.IOBase``'s
    ``readable()`` (False), and PyAV refuses a file object whose
    ``readable()`` is False (measured 2026-09-19 against streamlink 8.6.1
    and av 18.1.0: "File object has no read() method, or readable()
    returned False"). Sequential, non-seekable, so PyAV probes the format
    from the byte stream itself.
    """

    def __init__(self, fd: Any):
        self._fd = fd

    def read(self, size: int = -1) -> bytes:
        return self._fd.read(size)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def writable(self) -> bool:
        return False

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._fd.close()


class StreamlinkAudioSource:
    """Twitch ``audio_only`` HLS through streamlink, decoded by PyAV.

    A worker thread owns the blocking pieces (streamlink's segment reader
    and the decoder) and hands PCM chunks to the event loop through a
    bounded queue; ``open()`` returns the async iterator that drains it.
    Closing the iterator stops the thread. streamlink's Twitch plugin is
    asked to filter ad segments (``disable-ads``), so an ad break shows up
    as a gap, never as an ad read in the transcript.
    """

    def __init__(self, channel: str):
        self._channel = channel.lower()
        self.dropped_chunks = 0

    @property
    def url(self) -> str:
        return f"https://www.twitch.tv/{self._channel}"

    def open(self) -> AsyncIterator[bytes]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[bytes]:
        streamlink_mod, av = _import_deps()
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=int(QUEUE_SECONDS / CHUNK_SECONDS))
        done = object()
        stop = threading.Event()
        holder: dict[str, Any] = {}

        def _offer(item: Any) -> None:
            try:
                queue.put_nowait(item)
            except asyncio.QueueFull:
                self.dropped_chunks += 1
                if self.dropped_chunks == 1 or self.dropped_chunks % 100 == 0:
                    logger.warning(
                        "Stream audio consumer is behind: %d chunk(s) dropped", self.dropped_chunks
                    )

        def _relay(item: Any) -> None:
            # The loop may already be closed at process shutdown.
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_offer, item)

        def worker() -> None:
            try:
                fd = self._open_stream(streamlink_mod)
                holder["fd"] = fd
                try:
                    if not stop.is_set():
                        self._decode(av, fd, stop, _relay)
                finally:
                    with contextlib.suppress(Exception):
                        fd.close()
                _relay(done)
            except BaseException as e:  # noqa: BLE001 - relayed to the loop as the failure
                _relay(e)

        thread = threading.Thread(target=worker, name="twitch-listener-audio", daemon=True)
        thread.start()
        try:
            while True:
                item = await queue.get()
                if item is done:
                    return
                if isinstance(item, BaseException):
                    raise item
                yield item
        finally:
            stop.set()
            fd = holder.get("fd")
            if fd is not None:
                # NEVER close on the loop thread: streamlink's close() joins
                # its segment threads (up to the 60 s stream timeout during a
                # stall), which would freeze EventSub keepalives and chat.
                threading.Thread(
                    target=self._close_quietly, args=(fd,), name="twitch-listener-close", daemon=True
                ).start()

    @staticmethod
    def _close_quietly(fd: Any) -> None:
        with contextlib.suppress(Exception):
            fd.close()

    def _open_stream(self, streamlink_mod: Any) -> Any:
        session = streamlink_mod.Streamlink()
        session.set_option("stream-timeout", 60)
        session.set_option("hls-live-edge", 2)
        _name, plugin_class, resolved_url = session.resolve_url(self.url)
        plugin = plugin_class(session, resolved_url, {"disable-ads": True, "low-latency": False})
        streams = plugin.streams()
        if not streams:
            raise RuntimeError(f"no streams for #{self._channel} (offline?)")
        for name in _PREFERRED_STREAMS:
            stream = streams.get(name)
            if stream is not None:
                logger.info("Stream audio source opened: #%s (%s)", self._channel, name)
                return stream.open()
        raise RuntimeError(
            f"no usable rendition for #{self._channel}: {', '.join(sorted(streams))}"
        )

    @staticmethod
    def _decode(av: Any, fd: Any, stop: threading.Event, offer: Callable[[bytes], None]) -> None:
        """Decode the MPEG-TS byte stream to 16 kHz mono s16 and offer chunks."""
        chunk_bytes = int(CHUNK_SECONDS * BYTES_PER_SECOND)
        pending = bytearray()
        container = av.open(_ReadableStream(fd), mode="r")
        try:
            resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
            for frame in container.decode(audio=0):
                if stop.is_set():
                    return
                for out in resampler.resample(frame):
                    # planes[0] may carry alignment padding past the samples.
                    pending += bytes(out.planes[0])[: out.samples * SAMPLE_WIDTH]
                while len(pending) >= chunk_bytes:
                    offer(bytes(pending[:chunk_bytes]))
                    del pending[:chunk_bytes]
            if pending:
                offer(bytes(pending))
        finally:
            with contextlib.suppress(Exception):
                container.close()
