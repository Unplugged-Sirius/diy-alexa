"""Entry point:

  python -m assistant                 the real thing (wake word + mic)
  python -m assistant --check         test every part (Claude, Groq, mic, speaker, mpv) and explain problems
  python -m assistant --text          type instead of talking
  python -m assistant --ask "..."     one request, then exit (add --mute to skip audio)
  python -m assistant --list-devices  show microphones / speakers
  python -m assistant --test-mic      live mic level + wake word score, for tuning
"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import sys
import time

from . import config


def setup_logging(root, verbose: bool):
    fmt = "%(asctime)s %(levelname)-7s %(name)-8s %(message)s"
    handlers = [logging.StreamHandler(sys.stdout),
                logging.handlers.RotatingFileHandler(root / "logs" / "assistant.log", maxBytes=2_000_000,
                                                     backupCount=3, encoding="utf-8")]
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, format=fmt, handlers=handlers)
    for noisy in ("httpx", "httpx2", "httpcore", "urllib3", "anthropic", "websockets", "asyncio", "azure",
                  "msal", "aiohttp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def list_devices():
    import sounddevice as sd

    from .audio import input_candidates, resolve_device
    print("Microphones (best first; 'auto' picks the top one if it's an external mic):")
    for i, name, api, score in input_candidates():
        tag = {2: "external", 1: "mic", 0: ""}[score]
        print(f"  #{i:<3} {name:<55} {api:<20} {tag}")
    auto = resolve_device("auto", "input")
    print(f"\n  input_device = \"auto\" -> {'#' + str(auto) if auto is not None else 'system default'}")
    print("\nSpeakers:")
    for i, d in enumerate(sd.query_devices()):
        if d["max_output_channels"] > 0:
            print(f"  #{i:<3} {d['name']:<55} {sd.query_hostapis(d['hostapi'])['name']}")
    print("\nDefault (input, output):", sd.default.device)
    print('Set [audio] input_device in config.toml to a number, part of a name (e.g. "USB"), or "auto".')


def test_mic(cfg):
    """Shows live mic level and wake-word score so you can tune threshold/placement."""
    import numpy as np

    from .audio import make_mic
    from .wakeword import WakeWord
    aec = getattr(cfg, "aec", None)
    mic = make_mic(cfg.audio.input_device, getattr(aec, "mode", "auto") if aec else "auto", cfg.audio.output_device)
    ww = WakeWord(cfg.wakeword.model)
    mic.start()
    print(f"Echo cancellation: {'on' if getattr(mic, 'aec', None) else 'off'}")
    print(f"Mic: {mic.name}\nSpeak, and say '{cfg.assistant.name}' a few times. "
          f"Threshold is {cfg.wakeword.threshold}. Ctrl+C to stop.")
    peak, t_print, t_peak = 0.0, time.time(), time.time()
    try:
        while True:
            f = mic.read(timeout=3)
            s = ww.score(f)
            peak = max(peak, s)
            if time.time() - t_print > 0.25:
                level = float(np.sqrt(np.mean(f.astype(np.float32) ** 2)))
                bar = "#" * int(min(40, level / 100))
                hit = "  <-- WAKE" if peak >= float(cfg.wakeword.threshold) else ""
                print(f"\rlevel {level:6.0f} {bar:<40} wake {s:.2f} (peak 3s {peak:.2f}){hit}     ",
                      end="", flush=True)
                t_print = time.time()
            if time.time() - t_peak > 3:
                peak, t_peak = 0.0, time.time()
    except KeyboardInterrupt:
        print()
    finally:
        mic.stop()


def record_wake(cfg, count: int):
    """Record yourself saying the wake word N times -> data/wake_samples/*.wav, to train it on YOUR voice
    (see training/wakeword/README.md). Vary distance, loudness and speed; some with music playing helps too."""
    import wave

    import numpy as np

    from . import sounds
    from .audio import FRAME, SAMPLE_RATE, Mic, Speaker
    from .vad import rms
    out = cfg.root / "data" / "wake_samples"
    out.mkdir(parents=True, exist_ok=True)
    mic, spk = Mic(cfg.audio.input_device), Speaker(cfg.audio.output_device)
    mic.start()
    word = cfg.assistant.name
    print(f"Recording {count} samples of you saying '{word}' (mic: {mic.name}).\n"
          "After each beep, say it once - naturally, like you'd call the speaker. Mix it up: near/far, soft/loud.")
    saved = 0
    try:
        for i in range(count):
            input(f"[{i + 1}/{count}] press Enter, then say '{word}' after the beep...")
            spk.play(sounds.done_chime(), sounds.SR, gain=0.4)
            mic.drain()
            frames = [mic.read(timeout=3) for _ in range(int(2.2 * SAMPLE_RATE / FRAME))]
            x = np.concatenate(frames)
            levels = np.array([rms(f) for f in frames])
            if levels.max() < 4 * max(20.0, np.median(levels)):
                print("   didn't hear anything clear - skipped")
                continue
            loud = np.where(levels > 0.25 * levels.max())[0]  # trim to the spoken part + 0.25 s margins
            a = max(0, (loud[0] - 3) * FRAME)
            b = min(len(x), (loud[-1] + 4) * FRAME)
            path = out / f"{word.lower()}_{int(time.time())}_{i:02d}.wav"
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(SAMPLE_RATE)
                w.writeframes(x[a:b].astype(np.int16).tobytes())
            saved += 1
            print(f"   saved {path.name} ({(b - a) / SAMPLE_RATE:.1f}s)")
    except KeyboardInterrupt:
        print()
    finally:
        mic.stop()
    print(f"\n{saved} samples in {out}. Retrain with: see training/wakeword/README.md")


def audition(cfg):
    """Play the same English + Kannada lines in each candidate voice, so you can pick by ear."""
    import os

    from .audio import Speaker
    from .tts import AzureVoice, EdgeVoice, SarvamVoice
    from .tts import parse_expression
    spk = Speaker(cfg.audio.output_device)
    lines = ["[laugh] Haha, Maggi at three in the morning? Respect. Eight minutes, starting now.",
             "[excited] ಸೂಪರ್! ಇವತ್ತು ಮಳೆ ಬರಲ್ಲ ಮಚ್ಚಾ, umbrella ಬೇಡ. Kesariya ಹಾಕ್ಲಾ?",
             "[sad] ಛೇ, ಅದು ಕೇಳಿ ಬೇಜಾರಾಯ್ತು. ನಾನಿದ್ದೀನಿ, ಹೇಳು."]
    az_key, az_res = os.environ.get("ANTHROPIC_FOUNDRY_API_KEY", ""), os.environ.get("ANTHROPIC_FOUNDRY_RESOURCE", "")
    cands = []
    if os.environ.get("SARVAM_API_KEY"):
        for v in ("chetan_kn_conversation", "gokul", "vijay", "shubh", "chaitra_kn_conversation"):
            cands.append((f"Sarvam  {v}", SarvamVoice(os.environ["SARVAM_API_KEY"], v, cfg.tts.rate)))
    if az_key and az_res:
        for v in ("en-IN-ArjunIndicNeural", "en-IN-PrabhatIndicNeural"):
            cands.append((f"Azure   {v}", AzureVoice(az_res, az_key, v, cfg.tts.rate)))
    cands.append(("Free    Edge Prabhat + Gagan", EdgeVoice("en-IN-PrabhatNeural", "kn-IN-GaganNeural", cfg.tts.rate)))
    for i, (label, v) in enumerate(cands, 1):
        print(f"\n{i}. {label}")
        for line in lines:
            try:
                emotion, clean = parse_expression(line)
                audio, rate = v.render(clean, emotion)
                spk.play(audio, rate, gain=0.8)
            except Exception as e:
                print(f"   failed: {e}")
        time.sleep(0.6)
    print("\nPick one in the dashboard (Settings -> Voice) or set [tts] voice in config.toml.")


def check(cfg) -> int:
    """Doctor: tests each piece and says what to fix."""
    ok = True

    def row(name, good, msg):
        nonlocal ok
        ok &= bool(good)
        print(f"  [{'OK' if good else '!!'}] {name:<14} {msg}")

    print(f"Checking DIY {cfg.assistant.name} ({cfg.root})\n")
    # Claude
    try:
        from .brain import Brain
        from .llm import auth_mode

        class _TB:
            def specs(self): return []
            def terminal_tools(self): return set()
            def extra_rules(self): return ""
            def run(self, *_): return {}
        b = Brain(cfg, _TB())
        b.system_text = "You are a terse test."
        b.tools = []
        t0 = time.time()
        r = b.client.messages.create(model=b.model, max_tokens=300, system="Reply with one word.",
                                     messages=[{"role": "user", "content": "Say ready."}],
                                     **({"output_config": {"effort": b.effort}} if b.effort else {}))
        txt = " ".join(x.text for x in r.content if x.type == "text").strip()
        row("Claude", True, f"{b.model} answered {txt!r} in {time.time() - t0:.1f}s (auth: {auth_mode()})")
        if b.fallback_model:
            try:
                b.client.messages.create(model=b.fallback_model, max_tokens=200,
                                         messages=[{"role": "user", "content": "Say ok."}])
                row("Fallback", True, f"{b.fallback_model} reachable")
            except Exception as e:
                row("Fallback", False, f"{b.fallback_model}: {str(e)[:150]} (set [llm] fallback_model = \"\" "
                                       "to disable)")
    except Exception as e:
        row("Claude", False, f"{type(e).__name__}: {str(e)[:300]}")
    # Groq
    try:
        import requests
        key = os.environ.get("GROQ_API_KEY", "")
        if not key:
            row("Groq STT", False, "GROQ_API_KEY missing in .env")
        else:
            r = requests.get("https://api.groq.com/openai/v1/models", headers={"Authorization": f"Bearer {key}"},
                             timeout=10)
            row("Groq STT", r.ok, "key works" if r.ok else f"HTTP {r.status_code}: {r.text[:150]}")
    except Exception as e:
        row("Groq STT", False, str(e)[:200])
    # mpv
    from .music import find_mpv
    mpv = find_mpv(cfg.music.mpv_path)
    row("mpv", bool(mpv), mpv or "not found - install mpv for music (see README)")
    # TTS
    try:
        from .tts import make_tts
        tts = make_tts(cfg)
        for label, text in (("Voice", "Testing."), ("Kannada voice", "ಪರೀಕ್ಷೆ ನಡೀತಿದೆ.")):
            t0 = time.time()
            audio, rate = tts.synth(text)
            row(label, len(audio) > 0, f"{tts.provider}:{tts.voice}, {time.time() - t0:.1f}s")
    except Exception as e:
        row("Voice", False, str(e)[:200])
    # Mic + speaker
    try:
        from .audio import Mic, make_echo_canceller
        m = Mic(cfg.audio.input_device)
        m.start()
        m.read(timeout=3)
        row("Microphone", True, m.name)
        m.stop()
        aec = make_echo_canceller(getattr(getattr(cfg, "aec", None), "mode", "auto"), cfg.audio.output_device)
        row("Echo cancel", aec is not None, "on - wake word works over music and while it talks" if aec else
            "off - pip install livekit soundcard (needed for barge-in / music)")
        if aec:
            aec.stop()
    except Exception as e:
        row("Microphone", False, f"{str(e)[:200]} - try --list-devices")
    try:
        from .wakeword import WakeWord
        WakeWord(cfg.wakeword.model)
        row("Wake word", True, cfg.wakeword.model)
    except Exception as e:
        row("Wake word", False, str(e)[:200])
    print("\nAll good!" if ok else "\nFix the [!!] lines above, then run this again.")
    return 0 if ok else 1


def main():
    p = argparse.ArgumentParser(prog="assistant", description="DIY Alexa")
    p.add_argument("--config", help="path to config.toml")
    p.add_argument("--text", action="store_true", help="type instead of talking (no mic needed)")
    p.add_argument("--ask", metavar="TEXT", help="handle one request and exit")
    p.add_argument("--mute", action="store_true", help="don't play any audio (with --text / --ask)")
    p.add_argument("--list-devices", action="store_true", help="show audio devices and exit")
    p.add_argument("--test-mic", action="store_true", help="live mic level + wake word score")
    p.add_argument("--check", action="store_true", help="test every part and explain problems")
    p.add_argument("--mic-file", metavar="WAV", help="feed a WAV file in as the microphone (testing)")
    p.add_argument("--record-wake", metavar="N", type=int, help="record yourself saying the wake word N times")
    p.add_argument("--voices", action="store_true", help="hear each voice (English + Kannada) and pick one")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    cfg = config.load(args.config)
    if args.mic_file:
        cfg.audio.input_device = "file:" + args.mic_file
    if args.list_devices:
        list_devices()
        return
    setup_logging(cfg.root, args.verbose)
    if args.check:
        sys.exit(check(cfg))
    if args.test_mic:
        test_mic(cfg)
        return
    if args.voices:
        audition(cfg)
        return
    if args.record_wake:
        record_wake(cfg, args.record_wake)
        return

    from .app import Assistant
    text_mode = bool(args.text or args.ask)
    app = Assistant(cfg, text_mode=text_mode, muted=args.mute, warm_up=not args.ask)
    try:
        if args.ask:
            app.start_services()
            reply = app.handle_text(args.ask, source="cli")
            print(f"{cfg.assistant.name.lower()}> {reply or '(done)'}")
            if app.music and app.music.is_active() and not args.mute:
                print("(music is playing - Ctrl+C to stop)")
                while True:
                    time.sleep(1)
        elif args.text:
            app.run_text()
        else:
            app.run()
    except KeyboardInterrupt:
        pass
    finally:
        app.close()


if __name__ == "__main__":
    main()
