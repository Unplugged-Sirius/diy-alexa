# STG: a DIY smart speaker

A home voice assistant in the spirit of an Echo: say the wake word, hear the chime, and talk to it in **English, Kannada or Kanglish**. It plays music and radio, runs timers, alarms and reminders, keeps lists, remembers things, controls the smart home and looks anything up on the internet. Claude (Sonnet 5.5 on **Microsoft Foundry / Azure**, Opus 5.5 as fallback) is the brain. It's built for a Raspberry Pi 3B plus any speaker, developed on a Windows laptop, and the same code runs on both.

```
 USB mic ─► echo cancellation ─► wake word (local, always on) ─► end-of-speech ─► Whisper large-v3 / Sarvam
            (removes its own         │  talk over it = it stops and listens          (English + Kannada + Kanglish)
             music + voice)          │                       instant: stop/pause/next/volume/time ◄┤
                                     │                                                             ▼
                                     │            Claude Sonnet 5.5 on Foundry (streaming, tools, web search)
                                     │              ├─ music (YouTube Music) / radio ─► mpv
                                     │              ├─ timers, alarms (repeat, wake-to-music, snooze), reminders, sleep timer
                                     │              ├─ lists, long-term memory, weather, smart home (Home Assistant)
                                     │              └─ web search                   ── failover ─► Claude Opus 5.5
                                     ▼                                                             ▼
 speaker ◄── sentence-by-sentence Azure voice (Prabhat: English + Kannada, one voice) ◄────────────┘
 phone / tablet ◄── glass dashboard + "Show mode" always-on screen (http://<device>:8765)
```

## What it does

| Feature | How |
|---|---|
| **English, Kannada, Kanglish** | Hears all three. Sarvam Saaras in *codemix* mode writes Kannada in Kannada script and English words (song names) in English; Groq Whisper large-v3 with a bilingual hint is the fallback. Replies in the language you used. For Kannada it uses casual Bengaluru Kannada. |
| **A character** | A cheeky Bengaluru friend: teases, has opinions, talks back when you're rude (then helps anyway), and accepts apologies smugly. He drops the act when you're down or it's serious. |
| **Natural, expressive voice** | Sarvam Bulbul *Chetan*: a native Kannada voice that also speaks English (~0.3–0.9 s per sentence). Claude marks emotions (`[laugh]`, `[excited]`, `[sarcastic]`, `[whisper]`, `[sad]`…) and uses real interjections (Haha, ಅಯ್ಯೋ, ಅಬ್ಬಾ). Each tag becomes a change in pace, pitch, loudness and expressiveness. Azure *Arjun Indic*, then the free voices, are the backups. `--voices` plays them all so you can pick by ear. |
| Wake word **"STG"** + chime | A custom model trained for this speaker that works far better over music than the stock "Alexa". Runs locally. |
| **Interrupt it, no wake word needed** | While it talks, just start talking ("actually, what time is it?"). It stops and listens. Saying the wake word also works. |
| **Works while music plays** | Echo cancellation removes the speaker's own sound from the mic. The music also dips the moment you start talking, and the wake word is more sensitive during songs. |
| **Lets you finish** | Talk for up to 45 s. If you pause mid-thought ("so what I want to know is…"), it notices the sentence isn't finished and keeps listening. |
| **Conversation mode** | Say the wake word once, then just keep talking. After every reply it listens ~7 s for your next sentence, with a soft blip. It ends when you go quiet, say "thanks" / "bye" / "ಸಾಕು", a pure action is done, or music starts. |
| Fast answers | Replies stream: the first sentence plays while Claude is still writing the rest. |
| Music, radio | YouTube Music ("play Kesariya", "play Arijit Singh", "90s Bollywood"), then similar songs. Radio stations ("play Radio Mirchi") show the live song title. |
| Instant commands | stop / pause / next / volume / time / date, also in Kannada ("ನಿಲ್ಲಿಸು", "ಮುಂದಿನ ಹಾಡು ಹಾಕು", "volume ಕಡಿಮೆ ಮಾಡು") |
| Timers, alarms, reminders | Repeating alarms, wake up to music, snooze, sleep timer. Saved to disk, so they survive reboots. |
| Lists and memory | "add milk to my shopping list", "remember that Priya's birthday is on 4 March" |
| Routines | "good morning", "good night", and your own in `config.toml` |
| Quiet hours | Speech is quieter at night. Asking for a volume at night overrides that until morning. |
| **Dashboard** | Frosted-glass phone/desktop app: tap to talk, hold to talk from the phone, now playing with album art, alarms, lists, memory, routines, settings, and a live mic/wake-word meter |
| **Show mode** | `/show`, an always-on tablet screen like an Echo Show: clock, weather, now playing, live captions, big snooze/stop, dims at night |
| Survives problems | Sonnet down → Opus. Azure voice down → free voice → offline voice. Mic unplugged → reconnects. |

---

## 1. Keys

`.env` holds the secrets (copy `.env.example`):

* **Claude on Microsoft Foundry:** `ANTHROPIC_FOUNDRY_RESOURCE` (the `xxx` in `https://xxx.services.ai.azure.com`) plus `ANTHROPIC_FOUNDRY_API_KEY`. The same key also powers the Azure voice. On a laptop you can leave the key empty and use `az login` instead, but don't do that on the Pi, because company tenants often force a fresh sign-in every ~16 hours.
* **Groq** (speech-to-text, free tier): `GROQ_API_KEY` from https://console.groq.com
* **Optional: Sarvam** (best for Kannada and Kanglish, free tier, no card): `SARVAM_API_KEY` from https://dashboard.sarvam.ai. With it, listening switches to Saaras automatically. Set `[tts] provider = "sarvam"` for its voices too.

## 2. Laptop (Windows)

```powershell
cd diy-alexa
powershell -ExecutionPolicy Bypass -File scripts\setup_windows.ps1   # venv, packages, mpv, then --check

.\.venv\Scripts\python -X utf8 -m assistant --check         # tests every part and says what to fix
.\.venv\Scripts\python -X utf8 -m assistant                 # the real thing; dashboard at http://localhost:8765
.\.venv\Scripts\python -X utf8 -m assistant --text          # type instead of talking
.\.venv\Scripts\python -X utf8 -m assistant --voices        # hear each voice in English + Kannada, pick one
.\.venv\Scripts\python -X utf8 -m assistant --test-mic      # live mic level + wake score
.\.venv\Scripts\python -X utf8 -m assistant --record-wake 30   # record yourself saying the wake word (training)
.\.venv\Scripts\python -X utf8 -m assistant --list-devices
```

(`-X utf8` makes the Windows console print Kannada correctly.)

**Your own mic:** plug it in. `input_device = "auto"` picks an external/USB mic, never a Bluetooth headset's hands-free mic, and reconnects if it's unplugged.

## 3. Raspberry Pi 3B

**Easiest: make the SD card on the laptop and let the Pi install itself.** Nothing to type on the Pi.

```bash
# 1. download Raspberry Pi OS Lite 64-bit (.img.xz + .sha256) from downloads.raspberrypi.com, then - as admin:
python scripts/pi_sd_card.py flash --disk <n> --expect "<card name>" --image raspios-lite.img.xz --sha256 <hash>
# 2. normal user, once the card's "bootfs" drive shows up (Wi-Fi must be 2.4 GHz for a Pi 3B):
ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519_stg_pi
python scripts/pi_sd_card.py prepare --wifi "<2.4 GHz network>" --ssh-key ~/.ssh/id_ed25519_stg_pi.pub
```
`flash` only touches a USB/SD disk whose name matches `--expect` (`Get-Disk` lists them), and reads back what it wrote. `prepare` writes cloud-init's `user-data` / `network-config` (user `stg`, Wi-Fi password taken from Windows, SSH key, hostname `stg`), copies the project and `.env`, and opens the dashboard to the Wi-Fi (`https`, random PIN). It prints the password and PIN at the end.

Put the card in the Pi, plug in the speaker (AUX) and power. On first boot `scripts/pi/install.sh` waits for Wi-Fi, runs `setup_pi.sh`, runs `--check`, then reboots (~30 min). STG then says it's ready. With no mic plugged in, it tells you the dashboard address instead. Progress is in `stg-setup-log.txt` on the card's boot drive. If a step fails it tries again on the next power-on. Then `ssh stg-pi` (or `ssh stg@stg.local`) gets you in.

**No mic yet?** Everything except the wake word works without one: open the dashboard on your phone and hold the button to talk. Plug in a USB mic later and it's picked up within ~30 s. A Bluetooth headset mic isn't worth it: it forces the "phone call" profile (8-16 kHz audio both ways), and on a Pi 3 Bluetooth shares the radio with Wi-Fi.

**By hand instead:**
1. Flash **Raspberry Pi OS Lite (64-bit)** with Raspberry Pi Imager (set Wi-Fi, SSH, username).
2. `scp -r diy-alexa pi@<pi-ip>:~/` (`.env` comes along).
3. On the Pi:
   ```bash
   cd ~/diy-alexa
   bash scripts/setup_pi.sh               # ~15-25 min; also sets up PipeWire echo cancellation
   .venv/bin/python -m assistant --check
   systemctl --user start diy-alexa       # starts on boot; journalctl --user -u diy-alexa -f for logs
   ```
4. Dashboard/tablet over Wi-Fi: in `config.toml` set `[web] host = "0.0.0.0"`, a `pin`, and `https = true` (needed for "talk from this phone" and for keeping the tablet awake; accept the self-signed certificate once). Open `https://<pi-name>.local:8765` or `/show`.
5. Optional **action button**: a push button between a GPIO pin and GND, then `[button] gpio = <pin>`. Press to talk; press again to stop.

**Speaker:** an **AUX cable** is the most reliable option for an always-on speaker. Bluetooth works (pairing steps below), but on a Pi 3 Wi-Fi and Bluetooth share one radio, so audio can stutter while music streams. Bluetooth speakers also sleep when idle and need reconnecting, and replies are ~0.2 s later. A cheap USB sound card sounds cleaner than the Pi's own jack.

<details><summary>Bluetooth pairing</summary>

```bash
bluetoothctl
  power on
  agent on
  default-agent
  scan on                 # put the speaker in pairing mode
  pair XX:XX:XX:XX:XX:XX
  trust XX:XX:XX:XX:XX:XX
  connect XX:XX:XX:XX:XX:XX
  quit
wpctl status && wpctl set-default <sink id>
```
Auto-reconnect: add `ExecStartPre=-/usr/bin/bluetoothctl connect XX:XX:XX:XX:XX:XX` under `[Service]` in `~/.config/systemd/user/diy-alexa.service`. Then re-run the echo-cancel part of `setup_pi.sh` so it follows the new speaker.
</details>

## Wake word

Say **"STG"**. Any of "S T G", "es tee gee" or "yes tee jee" works. It's a custom openWakeWord model (`models/stg.onnx`) trained by `training/wakeword/` on ~2,300 synthetic voices, mixed with Bollywood and English songs so it holds up while music plays. On held-out tests it catches **71% of wake words over moderately loud music, against 47% for the built-in "Alexa"**, with fewer false wakes (1.9/h vs 3.5/h). See `training/wakeword/REPORT.md`.

**Make it yours (recommended):** the training voices are synthetic, so real recordings of each family member make it much more reliable:

```powershell
.\.venv\Scripts\python -X utf8 -m assistant --record-wake 40    # say "STG" after each beep; some with music on
```

Then retrain (~40 min on the laptop) with the steps in `training/wakeword/README.md`. To go back to "Alexa", set `[wakeword] model = "alexa"`; `"alexa,models/stg.onnx"` answers to both.

## Tuning

| Symptom | Fix |
|---|---|
| Misses the wake word | Dashboard → More → Device: watch the wake meter while you say it. Lower `wakeword.threshold` (or Settings → Wake sensitivity). |
| Misses it over music | Lower `music_threshold` (0.3). A far-field USB mic helps the most. |
| Wakes up by itself | Raise `threshold` to 0.6–0.7. |
| Stops talking by itself | Set `barge_in.voice_interrupt = false` (the wake word still interrupts it). |
| Cuts you off | Raise `listen.end_silence_long_s` (2.0). |
| Mishears names | Add them to `stt.prompt` (and `stt.keyterms` for Sarvam). |
| Kannada sounds off | Run `--voices` and pick another (`gokul`, `vijay`, `shubh`…) in Settings or `[tts] voice`. |
| Too much / too little drama | The emotion → pace/pitch table is `EMOTIONS` in `assistant/tts.py`. |
| Music never starts | `logs/mpv.log`; usually `pip install -U "yt-dlp[default,deno]"`. |
| Answers too shallow | `[llm] effort = "medium"`. |

Logs: `logs/assistant.log` (each wake attempt including near-misses, transcript, tool call, timing and token use), `logs/turns.jsonl`, `logs/mpv.log`.

## How it's built (and why)

* **Echo cancellation:** WebRTC AEC3 (via `livekit`) with the speaker's loopback as reference, which removes 30–44 dB of the speaker's own sound on the laptop. On the Pi, PipeWire's native echo-cancel module does the same job with less CPU.
* **Streaming + sentence pipeline:** each finished sentence of Claude's streamed reply is synthesised and played while the next is being written. Claude opens with a short first sentence ("Sixty.", "ಸರಿ!"), and the first chunk may break at a comma, so the voice starts sooner.
* **Always warm:** a fresh HTTPS connection costs ~1 s from India and a warm one ~0.15 s. Claude, Sarvam (listening and voice), Azure and Groq connections are kept open while idle, and the 8.6K-token prompt is cached for an hour. Measured: Claude's first sentence in ~0.7 s, Sarvam voice in ~0.2–0.6 s, Sarvam listening ~0.2 s.
* **Actions speak immediately:** for "play X" / timers, Claude's line is spoken while the tool runs, not after.
* **Semantic end-of-speech:** at a pause it transcribes what you've said so far. Words like "…and", "…is," or a trailing comma mean you're not done, so it keeps listening.
* **Prompt caching:** the system prompt and tools are frozen per conversation, and time and now-playing go in each turn, so ~6K tokens come from cache every turn. Raw web-search results are dropped after a turn.
* **Simple one-step commands** speak the tool's confirmation without a second LLM call. Compound requests and Kannada requests get a real reply.
* **Failover:** Sonnet → Opus. Voice: Azure → Edge → offline. The main loop survives errors.

```
assistant/
  app.py        state machine, barge-in, talk-over, alarms, routines      api.py      dashboard API + events
  brain.py      Claude: streaming, tools, persona, languages, failover    llm.py      Foundry client
  tts.py        Azure / Sarvam / Edge voices, Kannada SSML, pipeline      stt.py      Whisper / Sarvam
  audio.py      mic auto-select, echo cancellation, resampling, speaker   vad.py      end-of-speech
  wakeword.py   openWakeWord        fastpath.py instant commands (EN + KN)  settings.py live settings
  music.py      YouTube Music + radio via mpv     radio.py    timers.py    store.py (memory, lists)
  web.py + webui/   glass dashboard + /show tablet mode                   certs.py    self-signed HTTPS
training/wakeword/  custom wake word training         tests/   python -m unittest discover -s tests
```

`python -m assistant --mic-file test.wav` feeds a recording in as the microphone, for repeatable end-to-end tests.

Note: playing YouTube through yt-dlp is unofficial and against YouTube's terms. That's fine for a personal project, but it can break whenever YouTube changes something.
