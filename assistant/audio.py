"""Microphone capture and speaker playback (sounddevice / PortAudio).

Works the same on Windows and on the Pi (PipeWire/ALSA). The mic:
  * picks a USB / array mic automatically (input_device = "auto"), never a Bluetooth hands-free
    profile (that would drop your Bluetooth speaker into low-quality call mode),
  * resamples properly to 16 kHz if the hardware can't do it (anti-aliased, stateful),
  * survives being unplugged and plugged back in.
"""
from __future__ import annotations

import logging
import os
import queue
import re
import threading
import time

import numpy as np

log = logging.getLogger("audio")

SAMPLE_RATE = 16000   # everything downstream (wake word, VAD, STT) uses 16 kHz mono int16
FRAME = 1280          # 80 ms - what openWakeWord likes

_EXTERNAL_MIC = re.compile(r"usb|respeaker|seeed|yeti|fifine|samson|seiren|hyperx|rode|maono|boya|webcam|"
                            r"camera|c9\d\d|brio|ps3|conference|xvf|anker|jabra|snowball", re.I)
_ARRAY_MIC = re.compile(r"array|microphone|mic", re.I)
_BAD_MIC = re.compile(r"hands-free|handsfree|headset.*bth|bthhfenum|stereo mix|loopback|monitor of|"
                      r"what u hear|sound mapper|primary sound|pc speaker", re.I)


def _sd():
    import sounddevice as sd  # imported lazily so --text mode works without PortAudio
    return sd


def _api_name(sd, d) -> str:
    try:
        return sd.query_hostapis(d["hostapi"])["name"]
    except Exception:
        return ""


def _api_rank(name: str) -> int:
    # Windows: MME resamples for us and is the most forgiving. Linux: prefer ALSA (PipeWire/Pulse behind it).
    order = ["MME", "ALSA", "Windows DirectSound", "Core Audio", "Windows WASAPI", "Windows WDM-KS", "JACK"]
    return order.index(name) if name in order else len(order)


def _mic_score(name: str) -> int:
    """2 = external mic (USB, ReSpeaker, webcam...), 1 = some other microphone, 0 = unknown input."""
    if _EXTERNAL_MIC.search(name):
        return 2
    return 1 if _ARRAY_MIC.search(name) else 0


def input_candidates() -> list[tuple[int, str, str, int]]:
    """(index, name, host api, score) for every usable mic, best first."""
    sd = _sd()
    out = []
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] <= 0 or _BAD_MIC.search(d["name"]):
            continue
        api = _api_name(sd, d)
        out.append((i, d["name"], api, _mic_score(d["name"])))
    out.sort(key=lambda c: (-c[3], _api_rank(c[2]), c[0]))
    return out


def resolve_device(spec, kind: str):
    """'' -> system default; 'auto' -> best mic; '3' -> index 3; 'USB' -> first device whose name contains it."""
    if spec in ("", None, "default"):
        return None
    sd = _sd()
    if kind == "input" and str(spec).lower() == "auto":
        if system_echo_cancel_active():
            return None  # Pi: the default IS the echo-cancelled mic - opening the USB mic directly would skip the AEC
        cands = input_candidates()
        if cands and cands[0][3] >= 2:
            i, name, api, _ = cands[0]
            log.info("Auto-selected external mic #%d: %s (%s)", i, name, api)
            return i
        return None  # no external mic: the system default is as good as anything
    if isinstance(spec, int) or str(spec).isdigit():
        return int(spec)
    best = None
    for i, d in enumerate(sd.query_devices()):
        chans = d["max_input_channels"] if kind == "input" else d["max_output_channels"]
        if chans > 0 and str(spec).lower() in d["name"].lower():
            rank = _api_rank(_api_name(sd, d))
            if best is None or rank < best[0]:
                best = (rank, i)
    if best:
        return best[1]
    log.warning("No %s device matching %r - using the default", kind, spec)
    return None


def device_name(index) -> str:
    try:
        sd = _sd()
        d = sd.query_devices(index, "input") if index is None else sd.query_devices(index)
        return d["name"]
    except Exception:
        return str(index)


class StreamResampler:
    """Stateful resampler for live audio: windowed-sinc anti-alias filter + fractional interpolation.
    Pure numpy, cheap enough for a Pi 3B."""

    def __init__(self, src: int, dst: int, taps: int = 63):
        self.src, self.dst = src, dst
        self.step = src / dst
        cutoff = 0.42 * min(1.0, dst / src)   # cycles/sample at the source rate
        n = np.arange(taps) - (taps - 1) / 2
        h = 2 * cutoff * np.sinc(2 * cutoff * n) * np.hamming(taps)
        self.h = (h / h.sum()).astype(np.float32)
        self.tail = np.zeros(taps - 1, np.float32)
        self.last = 0.0
        self.q = 1.0

    def process(self, x: np.ndarray) -> np.ndarray:
        if self.src == self.dst or len(x) == 0:
            return x
        buf = np.concatenate([self.tail, x.astype(np.float32)])
        y = np.convolve(buf, self.h, mode="valid")
        self.tail = buf[len(buf) - (len(self.h) - 1):]
        yy = np.concatenate([[self.last], y])
        qs = np.arange(self.q, len(yy) - 1, self.step)
        if len(qs):
            i = qs.astype(np.int64)
            frac = (qs - i).astype(np.float32)
            out = yy[i] * (1 - frac) + yy[i + 1] * frac
            self.q = qs[-1] + self.step - len(y)
        else:
            out = np.zeros(0, np.float32)
            self.q -= len(y)
        self.last = float(y[-1])
        return np.clip(out, -32768, 32767).astype(np.int16)


def resample(x: np.ndarray, src: int, dst: int) -> np.ndarray:
    """One-shot resample of a whole clip (used for playback when the device needs another rate)."""
    if src == dst or len(x) == 0:
        return x
    if x.dtype == np.int16:
        return StreamResampler(src, dst).process(x)
    scaled = (x.astype(np.float32) * 32767).astype(np.int16)
    return StreamResampler(src, dst).process(scaled).astype(np.float32) / 32767


class EchoCanceller:
    """Acoustic echo cancellation, like a real smart speaker: whatever the speaker is playing (music, our own
    voice, chimes) is captured from the system's loopback/monitor and subtracted from the mic with the WebRTC
    AEC3 engine (via the `livekit` package - wheels for Windows x64 and Linux aarch64/Pi).
    Measured on the laptop: 30-44 dB of echo removed once converged, the user's voice untouched - so the
    wake word works while music plays and you can interrupt it while it talks."""

    CHUNK = 160  # 10 ms at 16 kHz - what the WebRTC APM processes

    def __init__(self, output_device: str = "", noise_suppression: bool = True):
        import soundcard  # noqa: F401  (fail early)
        from livekit import rtc
        self.rtc = rtc
        self.apm = rtc.AudioProcessingModule(echo_cancellation=True, noise_suppression=noise_suppression,
                                             high_pass_filter=True)
        self.output_device = output_device
        self.ref_q: queue.Queue[np.ndarray] = queue.Queue(maxsize=300)   # 3 s of reference
        self._mic_buf = np.zeros(0, dtype=np.int16)
        self._stop = threading.Event()
        self.speaker_name = ""
        self.ref_active = False
        threading.Thread(target=self._loopback_loop, name="aec-loopback", daemon=True).start()

    def _pick_speaker(self, sc):
        if self.output_device:
            for s in sc.all_speakers():
                if self.output_device.lower() in s.name.lower():
                    return s
        return sc.default_speaker()

    def _loopback_loop(self):
        import warnings

        if os.name == "nt":  # WASAPI is COM: every thread that touches it must initialise COM first
            import ctypes
            ctypes.windll.ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
        import soundcard as sc
        warnings.filterwarnings("ignore", module="soundcard")  # "data discontinuity" chatter
        while not self._stop.is_set():
            try:
                spk = self._pick_speaker(sc)
                self.speaker_name = spk.name
                lb = sc.get_microphone(id=str(spk.name), include_loopback=True)
                log.info("Echo cancellation on (reference: %s)", spk.name)
                rs = StreamResampler(48000, SAMPLE_RATE)
                buf = np.zeros(0, np.int16)
                checked = time.time()
                with lb.recorder(samplerate=48000, channels=1, blocksize=480) as rec:
                    while not self._stop.is_set():
                        x = rec.record(numframes=480)[:, 0]
                        buf = np.concatenate([buf, rs.process((np.clip(x, -1, 1) * 32767).astype(np.int16))])
                        while len(buf) >= self.CHUNK:
                            try:
                                self.ref_q.put_nowait(buf[:self.CHUNK].copy())
                            except queue.Full:
                                pass
                            buf = buf[self.CHUNK:]
                        if time.time() - checked > 5:  # follow the user switching speakers/headphones
                            checked = time.time()
                            if self._pick_speaker(sc).name != spk.name:
                                log.info("Output device changed - re-attaching echo cancellation")
                                break
            except Exception as e:
                log.warning("Echo-cancellation reference unavailable (%s) - retrying in 5 s", e)
                self._stop.wait(5)

    def process(self, x: np.ndarray) -> np.ndarray:
        """Mic audio (16 kHz int16, any length) in, echo-free audio out (may lag by < 10 ms)."""
        self._mic_buf = np.concatenate([self._mic_buf, x])
        out = []
        n = len(self._mic_buf) // self.CHUNK * self.CHUNK
        for i in range(0, n, self.CHUNK):
            fed = False
            while True:  # feed every reference chunk that has arrived (it leads the echo it causes)
                try:
                    ref = self.ref_q.get_nowait()
                except queue.Empty:
                    break
                self.apm.process_reverse_stream(self.rtc.AudioFrame(ref.tobytes(), SAMPLE_RATE, 1, self.CHUNK))
                fed = True
            self.ref_active = fed or self.ref_active
            f = self.rtc.AudioFrame(self._mic_buf[i:i + self.CHUNK].tobytes(), SAMPLE_RATE, 1, self.CHUNK)
            self.apm.process_stream(f)
            out.append(np.frombuffer(f.data, dtype=np.int16).copy())
        self._mic_buf = self._mic_buf[n:]
        return np.concatenate(out) if out else np.zeros(0, np.int16)

    def stop(self):
        self._stop.set()


def system_echo_cancel_active() -> bool:
    """Linux/Pi: is PipeWire's own echo-cancel source the default mic? (set up by scripts/setup_pi.sh -
    same WebRTC engine, but native code, so it's much lighter on a Pi 3B than doing it in Python)"""
    import shutil
    import subprocess
    if os.name == "nt" or not shutil.which("pactl"):
        return False
    try:
        out = subprocess.run(["pactl", "get-default-source"], capture_output=True, text=True, timeout=3).stdout
        return "echo" in out.lower()
    except Exception:
        return False


def physical_mic_present() -> bool | None:
    """Linux: is a real microphone (USB, Bluetooth...) connected? None = can't tell (Windows).
    With PipeWire's echo-cancel source as the default, "the mic" opens fine even with nothing plugged in -
    so look at what is really there."""
    if os.name == "nt":
        return None
    import shutil
    import subprocess
    if shutil.which("pactl"):
        try:
            out = subprocess.run(["pactl", "list", "short", "sources"], capture_output=True, text=True,
                                 timeout=3).stdout
            names = [ln.split("\t")[1] for ln in out.splitlines() if ln.count("\t") >= 1]
            if names:
                return any(not n.endswith(".monitor") and "echo-cancel" not in n for n in names)
        except Exception:
            pass
    try:
        return "capture" in open("/proc/asound/pcm").read()
    except OSError:
        return None


def route_output(through_echo_cancel: bool) -> str | None:
    """Linux/Pi: pick the default speaker. PipeWire's echo-cancel filter only runs while a mic feeds it -
    with no mic plugged in, everything played to "echo-cancel-sink" (music, the voice) is silently dropped.
    So: no mic -> play straight to the real speaker; mic -> through echo-cancel, so the wake word works over
    the music. Playing streams follow the default. Returns the sink now in use (None = nothing to do)."""
    import shutil
    import subprocess
    if os.name == "nt" or not shutil.which("pactl"):
        return None
    try:
        run = lambda *a: subprocess.run(["pactl", *a], capture_output=True, text=True, timeout=5).stdout  # noqa: E731
        sinks = [ln.split("\t")[1] for ln in run("list", "short", "sinks").splitlines() if ln.count("\t") >= 1]
        if "echo-cancel-sink" not in sinks:
            return None  # no system echo cancellation set up: leave the user's choice alone
        real = [s for s in sinks if "echo-cancel" not in s]
        want = "echo-cancel-sink" if through_echo_cancel else (real[0] if real else None)
        if want and run("get-default-sink").strip() != want:
            run("set-default-sink", want)
            log.info("Speaker output: %s", "through echo cancellation" if through_echo_cancel else f"direct ({want})")
        return want
    except Exception as e:
        log.warning("Couldn't switch the speaker output: %s", e)
        return None


def make_echo_canceller(mode: str = "auto", output_device: str = "") -> EchoCanceller | None:
    mode = (mode or "auto").lower()
    if mode in ("off", "none", "false", "system"):
        return None
    if mode == "auto" and system_echo_cancel_active():
        log.info("Using the system's echo cancellation (PipeWire echo-cancel source)")
        return None
    try:
        return EchoCanceller(output_device)
    except Exception as e:
        log.warning("Echo cancellation unavailable (%s: %s) - install 'livekit soundcard' to enable it",
                    type(e).__name__, e)
        return None


class Mic:
    """Continuous 16 kHz capture, delivered as 1280-sample int16 frames on a queue."""

    def __init__(self, device="auto", aec: EchoCanceller | None = None):
        self.spec = device
        self.device = None
        self.aec = aec
        self.q: queue.Queue[np.ndarray] = queue.Queue(maxsize=250)  # ~20 s
        self._buf = np.zeros(0, dtype=np.int16)
        self._rate = SAMPLE_RATE
        self._resampler: StreamResampler | None = None
        self._stream = None
        self._lock = threading.Lock()
        self.last_frame_t = 0.0
        self.name = ""
        self.system_aec = False  # set by make_mic when the OS (PipeWire) cancels the echo for us

    def start(self):
        sd = _sd()
        with self._lock:
            self.device = resolve_device(self.spec, "input")
            if self.device is None and physical_mic_present() is False:
                raise RuntimeError("no microphone connected")
            info = sd.query_devices(self.device, "input")
            self.name = info["name"]
            native = int(info["default_samplerate"])
            channels = [1] + ([2] if info["max_input_channels"] >= 2 else [])
            last_err = None
            for rate in (SAMPLE_RATE, native, 48000, 44100):
                for ch in channels:
                    try:
                        self._open(sd, rate, ch)
                        log.info("Mic started: %s (#%s, %d Hz, %d ch)", self.name, self.device, rate, ch)
                        return
                    except Exception as e:
                        last_err = e
            raise RuntimeError(f"Couldn't open mic {self.name!r}: {last_err}")

    def _open(self, sd, rate, channels):
        self._rate = rate
        self._resampler = StreamResampler(rate, SAMPLE_RATE) if rate != SAMPLE_RATE else None
        self._buf = np.zeros(0, dtype=np.int16)
        self._stream = sd.InputStream(
            samplerate=rate, channels=channels, dtype="int16", device=self.device,
            blocksize=int(FRAME * rate / SAMPLE_RATE), callback=self._callback,
        )
        self._stream.start()
        self.last_frame_t = time.time()

    def _callback(self, indata, frames, time_info, status):
        if status:
            log.debug("mic status: %s", status)
        x = indata[:, 0].copy()
        if self._resampler is not None:
            x = self._resampler.process(x)
        if self.aec is not None:
            try:
                x = self.aec.process(x)
            except Exception as e:  # never let AEC trouble kill the mic
                log.warning("Echo cancellation failed (%s) - turning it off", e)
                self.aec = None
        self._buf = np.concatenate([self._buf, x])
        while len(self._buf) >= FRAME:
            chunk, self._buf = self._buf[:FRAME], self._buf[FRAME:]
            self.last_frame_t = time.time()
            try:
                self.q.put_nowait(chunk)
            except queue.Full:  # nobody is reading - drop the oldest audio
                try:
                    self.q.get_nowait()
                except queue.Empty:
                    pass
                self.q.put_nowait(chunk)

    def read(self, timeout: float | None = None) -> np.ndarray:
        return self.q.get(timeout=timeout)

    def drain(self):
        while True:
            try:
                self.q.get_nowait()
            except queue.Empty:
                return

    def stop(self):
        with self._lock:
            if self._stream:
                try:
                    self._stream.stop()
                    self._stream.close()
                except Exception:
                    pass
                self._stream = None

    def restart(self, rescan: bool = False):
        """Reopen the mic, e.g. after it was unplugged. rescan=True re-reads the device list (hot-plug)."""
        self.stop()
        if rescan:
            sd = _sd()
            try:
                sd._terminate()
                sd._initialize()
            except Exception as e:
                log.debug("PortAudio rescan failed: %s", e)
        self.start()


class FileMic:
    """Plays a WAV file into the pipeline as if it were the mic (real-time pace, then silence).
    For repeatable end-to-end tests:  python -m assistant --mic-file test.wav"""

    def __init__(self, path: str):
        import wave
        with wave.open(path) as w:
            rate, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
            raw = w.readframes(w.getnframes())
        if width != 2:
            raise ValueError("WAV must be 16-bit")
        x = np.frombuffer(raw, dtype=np.int16)
        if ch > 1:
            x = x.reshape(-1, ch)[:, 0].copy()
        self.audio = StreamResampler(rate, SAMPLE_RATE).process(x) if rate != SAMPLE_RATE else x
        self.q: queue.Queue[np.ndarray] = queue.Queue(maxsize=250)
        self.name = f"file:{path}"
        self.last_frame_t = time.time()
        self.finished = threading.Event()
        self._stop = threading.Event()

    def start(self):
        def feed():
            t0 = time.time()
            n = 0
            while not self._stop.is_set():
                i = n * FRAME
                chunk = self.audio[i:i + FRAME] if i < len(self.audio) else np.zeros(0, np.int16)
                if len(chunk) < FRAME:
                    if i >= len(self.audio):
                        self.finished.set()
                    chunk = np.concatenate([chunk, np.zeros(FRAME - len(chunk), np.int16)])
                n += 1
                self.last_frame_t = time.time()
                try:
                    self.q.put_nowait(chunk)
                except queue.Full:
                    pass
                time.sleep(max(0.0, t0 + n * FRAME / SAMPLE_RATE - time.time()))
        threading.Thread(target=feed, name="file-mic", daemon=True).start()

    def read(self, timeout: float | None = None) -> np.ndarray:
        return self.q.get(timeout=timeout)

    def drain(self):
        while not self.q.empty():
            self.q.get_nowait()

    def stop(self):
        self._stop.set()

    def restart(self, rescan: bool = False):
        pass


def make_mic(spec, aec_mode: str = "auto", output_device: str = ""):
    spec = spec if spec is not None else "auto"
    if str(spec).startswith("file:"):
        return FileMic(str(spec)[5:])
    aec = make_echo_canceller(aec_mode, output_device)
    mic = Mic(spec, aec=aec)
    # Pi: PipeWire's echo-cancel source does the job before the audio reaches us
    mic.system_aec = aec is None and (aec_mode or "auto").lower() in ("auto", "system") and system_echo_cancel_active()
    return mic


class Speaker:
    """Plays mono float32 audio. Each call opens its own stream so sounds can overlap
    (the OS mixer - PipeWire on the Pi, Windows audio on the laptop - mixes them)."""

    def __init__(self, device="", muted: bool = False):
        self.muted = muted
        self.device = None if muted else resolve_device(device, "output")
        self._rates: dict = {}

    def play(self, audio: np.ndarray, rate: int, gain: float = 1.0,
             stop: threading.Event | None = None, block: bool = True):
        if self.muted or audio is None or len(audio) == 0:
            return None
        if not block:
            t = threading.Thread(target=self._play, args=(audio, rate, gain, stop), daemon=True)
            t.start()
            return t
        self._play(audio, rate, gain, stop)
        return None

    def _play(self, audio, rate, gain, stop):
        sd = _sd()
        data = np.clip(audio.astype(np.float32) * gain, -1.0, 1.0)
        dev_rate = self._rates.get(rate, rate)
        if dev_rate != rate:
            data = resample(data, rate, dev_rate)
        try:
            stream = sd.OutputStream(samplerate=dev_rate, channels=1, dtype="float32", device=self.device)
        except Exception:
            dev_rate = int(sd.query_devices(self.device, "output")["default_samplerate"])
            self._rates[rate] = dev_rate
            data = resample(np.clip(audio.astype(np.float32) * gain, -1.0, 1.0), rate, dev_rate)
            stream = sd.OutputStream(samplerate=dev_rate, channels=1, dtype="float32", device=self.device)
        with stream:
            step = 2048
            for i in range(0, len(data), step):
                if stop is not None and stop.is_set():
                    break
                stream.write(data[i:i + step].reshape(-1, 1))
