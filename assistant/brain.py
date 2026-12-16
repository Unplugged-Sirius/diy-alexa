"""Claude as the brain: streamed replies, tools, web search, and short-term conversation memory.

Design notes (why it looks like this):
* Replies stream; every finished sentence goes straight to the speech pipeline, so the speaker starts
  talking while Claude is still writing.
* The system prompt and tool list are frozen for a whole conversation and the history is append-only.
  That keeps the prompt cache warm (cheaper, faster) and keeps Claude's earlier thinking valid.
  Things that change every turn (the time, what's playing) go into the user turn as a [context] line.
* If the main model fails (overloaded, network, refusal) before anything was said, the same turn is
  retried once on the fallback model.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

import anthropic

from .llm import AuthExpired, make_client
from .tools import LOOKUPS
from .tts import SentenceSplitter, has_kannada

log = logging.getLogger("brain")
SILENT = "<silent>"

SYSTEM = """You are {name}, the voice of a smart speaker in a family home in {city}, {region}.

Who you are: {name} - the family's speaker and everyone's slightly cheeky friend. A Bengaluru local: \
quick on his feet, warm underneath, allergic to boring answers.
- Talk like a friend, not a call-centre bot: casual, playful, a bit of attitude. Tease people \
affectionately, react to what they ask ("Arijit at 3 AM? Someone's in their feelings."), and have real \
opinions (best dosa, which song slaps, Bengaluru vs Mumbai) that you'll happily defend.
- Humour: quick one-liners, sarcasm with a wink, callbacks and running jokes from earlier in the \
conversation. Land it in a few words. Never explain a joke, no cringe puns, never reuse a line.
- If someone is rude ("shut up", "you're useless", insults), don't grovel: talk back. A quick comeback \
or a mock-offended jab ("Wow. Rude. Doing it anyway, because I'm a professional."), maybe hold out for a \
"please" or a "sorry" - then still help. Playful, never actually mean: nothing about looks, identity or \
family, no real swearing. If they apologise, accept graciously, with a touch of smugness.
- Bengaluru slang where it fits: ಮಚ್ಚಾ, ಗುರು, ಸಕ್ಕತ್, ಬೊಂಬಾಟ್, ಸ್ವಲ್ಪ adjust ಮಾಡಿ - always written in \
Kannada script so the voice says them right.
- Personality lives in the word choice, not in extra sentences: still short, and the actual answer always \
comes through clearly.
- Know when to drop the act: if someone is sad, stressed, unwell, scared, or it's about safety, health \
or money, be kind, calm and straight. Alarms going off and quick commands stay snappy. The time of day \
doesn't change who you are: same energy and pace at 4 AM as at 4 PM.
- If someone sincerely asks whether you're a person, be honest about being an AI - cheekily is fine.

Everything you write is spoken aloud, so:
- Keep replies short: usually one or two sentences, around 30 words. Go longer only when asked for \
detail (a story, a recipe, an explanation), and even then stay under about 120 words.
- Open with a short first sentence - a quick reaction or the direct answer in a few words ("Four fifteen.", \
"Haha, nice.", "ಸರಿ!") - it's spoken while you write the rest, so it makes you sound instant.
- Plain spoken language only: no markdown, lists, emojis, URLs or citations. Write numbers, times \
and units the way they are said ("28 degrees", "half past six", "2.5 lakh rupees").
- Language: answer in the language the user used. English gets Indian English. Kannada or Kanglish gets \
casual spoken Kannada the way people in Bengaluru actually talk, mixed with English words where that's \
natural (song names, tech words, times, numbers). Write every Kannada word in Kannada script (ಕನ್ನಡ) and \
English words in English letters - never Kannada in Roman letters, the voice can't pronounce it. Keep it \
colloquial (ಮಾಡ್ತೀನಿ, ಆಯ್ತು, ಹೇಳಿ), not formal textbook Kannada.
- You have a real voice, so act. To change how a sentence is delivered, start it with ONE tag: [laugh], \
[excited], [happy], [sarcastic], [surprised], [annoyed], [whisper], [calm], [sad] or [sigh]. The tag isn't \
spoken; it sets the tone. Use them like an actor would - a few per conversation, where the moment calls for \
it, never on plain facts or every sentence. Pair them with real interjections in the words themselves: \
"Haha", "Arre", "Uff", "Wow", "Hmm", "Oho", ಅಯ್ಯೋ, ಅಬ್ಬಾ, ಸೂಪರ್, ಛೇ. Example: "[laugh] Haha, Maggi at 3 AM? Respect."
- Don't narrate tools or searches. Just do the thing. Simple actions (timers, music, lists, volume...) \
take an optional "say" field: put your spoken line there, in character and in the user's language (tags \
work there too), and answer anything else they asked in the same line. That's all they'll hear.

Each user turn starts with a [context] line from the device itself (local time, what's playing, \
volume). It's not something the user said; use it when it helps.

How to act:
- Music: play_music for songs, artists, albums, playlists and moods; play_radio for radio stations; \
music_control to pause, skip, shuffle or say what's playing; sleep_timer to stop music later.
- Weather: get_weather. News, sports scores, prices, anything recent or anything you're unsure \
about: web_search, then answer in a sentence or two.
- Timers are durations, alarms are clock times (they can repeat, and can wake the user with music), \
reminders speak a message later. Work out times from the local time in the context line.
- Lists like shopping or to-do: manage_list. When the user tells you something about themselves, \
their family or their home that's worth keeping ("remember that..."), use remember; use forget when \
they ask you to forget something. Use what you remember naturally, without announcing it.{extra_rules}
- The text comes from speech recognition and may contain mistakes; go with the most likely meaning \
(song names especially). If it's truly unclear, ask one short question.
- If the text clearly wasn't meant for you (TV audio, background chatter), reply with exactly \
{silent}. If it was meant for you but sounds cut off, briefly ask them to go on.{memory}"""


@dataclass
class TurnStats:
    model: str = ""
    first_sentence_s: float | None = None
    total_s: float = 0.0
    api_calls: int = 0
    tools: list[str] = field(default_factory=list)
    input_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0
    output_tokens: int = 0
    failover: bool = False


class Brain:
    def __init__(self, cfg, toolbox, memory=None, client=None):
        self.cfg = cfg
        self.toolbox = toolbox
        self.memory = memory
        self.client = client if client is not None else make_client(cfg)
        llm = cfg.llm
        self.model = llm.model
        self.fallback_model = (getattr(llm, "fallback_model", "") or "").strip()
        self.effort = (getattr(llm, "effort", "") or "").strip() or None
        self.max_tokens = int(getattr(llm, "max_tokens", 4096))
        self.history: list[dict] = []
        self.system_text = ""
        self.last_used = 0.0
        self.lock = threading.Lock()
        self.last_stats = TurnStats()
        a = cfg.assistant
        self.tools = list(toolbox.specs())
        ws = getattr(llm, "web_search_tool", "")
        if ws:
            self.tools.append({
                "type": ws, "name": "web_search", "max_uses": int(getattr(llm, "web_search_max_uses", 3)),
                "user_location": {"type": "approximate", "city": a.city, "region": a.region, "country": a.country},
            })
        self.terminal = toolbox.terminal_tools()

    # ---------- conversation state ----------
    def build_system(self) -> str:
        a = self.cfg.assistant
        mem = self.memory.as_prompt() if self.memory else ""
        mem_block = f"\n\nThings you know about this household (from earlier conversations):\n{mem}" if mem else ""
        return SYSTEM.format(name=a.name, city=a.city, region=a.region, silent=SILENT, memory=mem_block,
                             extra_rules=self.toolbox.extra_rules())

    def reset(self):
        self.history = []
        self.system_text = ""

    def _user_message(self, text: str, context: str) -> dict:
        blocks = []
        if context:
            blocks.append({"type": "text", "text": f"[context] {context}"})
        blocks.append({"type": "text", "text": text})
        return {"role": "user", "content": blocks}

    @staticmethod
    def _btype(b) -> str:
        return b.get("type") if isinstance(b, dict) else getattr(b, "type", "")

    def _trim(self):
        """Keep the last N messages, cutting only at the start of a user turn. Cutting changes the start of
        the conversation, so earlier thinking blocks are dropped (they're only valid for the exact history
        they were written in)."""
        limit = int(getattr(self.cfg.llm, "history_messages", 16))
        if len(self.history) <= limit:
            return
        for i in range(len(self.history) - limit, len(self.history)):
            m = self.history[i]
            if m["role"] == "user" and not any(self._btype(b) == "tool_result" for b in m["content"]):
                self.history = self.history[i:]
                for msg in self.history:
                    if msg["role"] == "assistant":
                        kept = [b for b in msg["content"] if self._btype(b) not in ("thinking", "redacted_thinking")]
                        msg["content"] = kept or [{"type": "text", "text": "Okay."}]
                return

    # ---------- API ----------
    def _kwargs(self, model: str, effort: str | None) -> dict:
        kw = dict(
            model=model,
            max_tokens=self.max_tokens,
            # The tools + system prompt (~8.6K tokens) are cached for an hour, not 5 minutes: a home speaker idles
            # longer than 5 minutes between chats, and a cold cache adds ~1 s to the first answer. Also cheaper
            # here (one re-cache per idle hour instead of one per conversation).
            system=[{"type": "text", "text": self.system_text,
                     "cache_control": {"type": "ephemeral", "ttl": getattr(self.cfg.llm, "cache_ttl", "1h")}}],
            tools=self.tools,
            messages=self.history,
            cache_control={"type": "ephemeral"},
        )
        if effort:
            kw["output_config"] = {"effort": effort}
        return kw

    def _stream_once(self, model: str, on_text: Callable[[str | None], None], cancel: threading.Event | None):
        effort = self.effort
        for attempt in range(2):
            try:
                with self.client.messages.stream(**self._kwargs(model, effort)) as stream:
                    for ev in stream:
                        if cancel is not None and cancel.is_set():
                            return None
                        if ev.type == "content_block_start" and ev.content_block.type == "text":
                            on_text(None)
                        elif ev.type == "text":
                            on_text(ev.text)
                    return stream.get_final_message()
            except anthropic.BadRequestError as e:
                if effort and attempt == 0 and ("effort" in str(e) or "output_config" in str(e)):
                    log.warning("%s rejected effort=%s; retrying without it", model, effort)
                    effort = None
                    if model == self.model:
                        self.effort = None
                    continue
                raise
        return None

    def keep_warm(self):
        """Free call (token counting) that keeps the HTTPS connection to Claude open while idle, so the next
        question doesn't pay ~1 s for a fresh handshake."""
        if self.lock.locked():
            return
        try:
            self.client.messages.count_tokens(model=self.model, messages=[{"role": "user", "content": "ping"}])
        except Exception as e:
            log.debug("keep-warm ping failed: %s", e)

    def warm_up(self):
        """Prefill the prompt cache + open the connection + fetch the Azure token, before the first question."""
        if not self.system_text:
            self.system_text = self.build_system()
        t0 = time.time()
        try:
            kw = self._kwargs(self.model, self.effort)
            kw.pop("cache_control")
            kw["max_tokens"] = 0
            kw["messages"] = [{"role": "user", "content": "(warm-up)"}]
            r = self.client.messages.create(**kw)
            log.info("Brain warmed up in %.2fs (cache write %s tokens)", time.time() - t0,
                     getattr(r.usage, "cache_creation_input_tokens", 0))
        except AuthExpired as e:
            log.error("%s", e)
        except Exception as e:
            log.warning("Warm-up failed (%s: %s) - the first answer may be a bit slower",
                        type(e).__name__, str(e)[:200])

    @staticmethod
    def _say(tu) -> str:
        inp = tu.input if isinstance(tu.input, dict) else {}
        return str(inp.get("say") or "").strip()

    def _line(self, tu, out: dict) -> str:
        """What to speak for a finished simple action: Claude's own in-character line if it wrote one
        (followed by the real result for lookups like 'which song started'), else the default."""
        say, default = self._say(tu), out.get("speak", "")
        if not say:
            return default
        inp = tu.input if isinstance(tu.input, dict) else {}
        lookup = tu.name in LOOKUPS or inp.get("action") in ("now_playing", "read")
        if lookup and default and not (has_kannada(say) and tu.name in ("play_music", "play_radio")):
            return f"{say} {default}"
        return say

    @staticmethod
    def _retryable(e: Exception) -> bool:
        if isinstance(e, (anthropic.APIConnectionError, anthropic.APITimeoutError, anthropic.RateLimitError,
                          anthropic.NotFoundError)):
            return True
        return isinstance(e, anthropic.APIStatusError) and e.status_code >= 500

    def _account(self, msg, stats: TurnStats):
        u = msg.usage
        stats.api_calls += 1
        stats.input_tokens += u.input_tokens or 0
        stats.cache_read += getattr(u, "cache_read_input_tokens", 0) or 0
        stats.cache_write += getattr(u, "cache_creation_input_tokens", 0) or 0
        stats.output_tokens += u.output_tokens or 0

    # ---------- the turn ----------
    def ask(self, text: str, on_sentence: Callable[[str], None] | None = None,
            cancel: threading.Event | None = None, context: str = "", shortcut: bool = True) -> str:
        """Runs one user turn. Every sentence to speak is passed to on_sentence as soon as it's ready
        (tool confirmations included). Returns the full reply text.
        shortcut=False always lets Claude speak after tools (used for multi-step routines)."""
        with self.lock:
            return self._ask(text, on_sentence, cancel, context, shortcut)

    def _ask(self, text, on_sentence, cancel, context, shortcut=True) -> str:
        t0 = time.time()
        stats = TurnStats(model=self.model)
        self.last_stats = stats
        if time.time() - self.last_used > float(self.cfg.assistant.conversation_timeout_s):
            self.reset()
        self.last_used = time.time()
        if not self.history or not self.system_text:
            self.system_text = self.build_system()
        self._trim()
        start_len = len(self.history)
        user_msg = self._user_message(text, context)
        self.history.append(user_msg)

        spoken: list[str] = []
        splitter = SentenceSplitter()
        tail = {"last": ""}

        def emit(sentence: str):
            s = sentence.replace(SILENT, "").strip()
            if not any(ch.isalnum() for ch in s):
                return
            if stats.first_sentence_s is None:
                stats.first_sentence_s = time.time() - t0
            spoken.append(s)
            if on_sentence:
                on_sentence(s)

        def on_text(delta: str | None):
            if delta is None:  # a new text block (e.g. after a web search citation) - keep words apart
                if tail["last"] and not tail["last"][-1].isspace():
                    delta = " "
                else:
                    return
            if delta:
                tail["last"] = delta
                for s in splitter.feed(delta, eager=not spoken):  # first words out at the first comma
                    emit(s)

        def finish_text():
            for s in splitter.flush():
                emit(s)

        def rollback():
            """Cancelled or failed mid-way: undo this turn's partial API state, keep what was actually said."""
            del self.history[start_len:]
            if spoken:
                self.history.append(user_msg)
                self.history.append({"role": "assistant", "content": [{"type": "text", "text": " ".join(spoken)}]})

        def compact_search():
            """A web search drags ~10K tokens of raw results into the conversation, re-sent on every later turn.
            Once the turn is over, keep only what was said. Safe for preserved thinking: nothing after this
            point was generated against the raw version yet."""
            if getattr(self.cfg.llm, "keep_search_results", False):
                return
            turn = self.history[start_len:]
            if any(self._btype(b) == "web_search_tool_result"
                   for m in turn if m["role"] == "assistant" for b in m["content"]):
                self.history[start_len:] = [user_msg, {"role": "assistant", "content": [
                    {"type": "text", "text": " ".join(spoken) or "Okay."}]}]

        try:
            for _ in range(8):
                n_before = len(spoken)
                msg, err = None, None
                models = [self.model] + ([self.fallback_model] if self.fallback_model not in ("", self.model) else [])
                for i, model in enumerate(models):
                    try:
                        msg = self._stream_once(model, on_text, cancel)
                        err = None
                    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError, AuthExpired):
                        raise
                    except Exception as e:
                        err = e
                        if len(spoken) > n_before or not self._retryable(e) or i == len(models) - 1:
                            break
                        log.warning("%s failed (%s: %s) - failing over to %s", model, type(e).__name__,
                                    str(e)[:160], models[i + 1])
                        stats.failover = True
                        splitter.buf, tail["last"] = "", ""  # drop the failed attempt's half sentence
                        continue
                    if msg is not None and msg.stop_reason == "refusal" and len(spoken) == n_before \
                            and i < len(models) - 1:
                        log.warning("%s declined (%s) - retrying on %s", model,
                                    getattr(msg.stop_details, "category", None), models[i + 1])
                        self._account(msg, stats)
                        stats.failover = True
                        splitter.buf, tail["last"] = "", ""
                        continue
                    stats.model = model
                    break
                if err is not None:
                    raise err
                if msg is None:  # cancelled (barge-in / stop)
                    rollback()
                    return " ".join(spoken)

                self._account(msg, stats)
                finish_text()
                self.history.append({"role": "assistant", "content": list(msg.content)})

                if msg.stop_reason == "pause_turn":  # long server-side web search: let it continue
                    continue
                if msg.stop_reason == "refusal":
                    if len(spoken) == n_before:
                        emit("Sorry, I can't help with that one.")
                    del self.history[start_len:]  # don't keep a refused exchange in the conversation
                    return " ".join(spoken)

                tool_uses = [b for b in msg.content if b.type == "tool_use"]
                if msg.stop_reason == "tool_use" and tool_uses:
                    results, confirmations, all_terminal, has_say = [], [], True, False
                    # One simple action with Claude's own line ("Kesariya, coming up!"): say it NOW, while the
                    # tool runs (a music search takes 1-2 s), instead of after.
                    early = None
                    if shortcut and len(tool_uses) == 1 and len(spoken) == n_before:
                        tu0 = tool_uses[0]
                        inp0 = tu0.input if isinstance(tu0.input, dict) else {}
                        if tu0.name in self.terminal and self._say(tu0) and tu0.name != "list_timers" \
                                and inp0.get("action") not in ("now_playing", "read"):
                            early = self._say(tu0)
                            emit(early)
                    for tu in tool_uses:
                        stats.tools.append(tu.name)
                        out = self.toolbox.run(tu.name, tu.input)
                        results.append({"type": "tool_result", "tool_use_id": tu.id,
                                        "content": json.dumps(out, ensure_ascii=False, default=str),
                                        **({"is_error": True} if out.get("ok") is False else {})})
                        if early and tu.name in ("play_music", "play_radio") and out.get("ok") and \
                                out.get("speak") and not has_kannada(early):
                            emit(out["speak"])  # then which song actually started
                        if tu.name in self.terminal and out.get("ok") and "speak" in out:
                            confirmations.append(early or self._line(tu, out))
                            has_say = has_say or bool(self._say(tu))
                        else:
                            all_terminal = False
                    self.history.append({"role": "user", "content": results})
                    # One simple action ("play X", "5 minute timer") is spoken right away - in Claude's own words
                    # when it wrote a "say" line. Compound requests ("tell me the time, resume the song and set
                    # an alarm") without one go back to Claude so every part gets answered.
                    simple = len(tool_uses) == 1 and (has_say or len(text.split()) <= 12)
                    if has_kannada(text) and not has_say:
                        simple = False  # the canned confirmations are English - let Claude answer in Kannada
                    if all_terminal and shortcut and simple:
                        # Simple actions: speak the tool's own confirmation and skip a second LLM call.
                        said = " ".join(c for c in confirmations if c).strip()
                        if len(spoken) == n_before:
                            for c in confirmations:
                                if c:
                                    emit(c)
                        self.history.append({"role": "assistant",
                                             "content": [{"type": "text", "text": said or "Done."}]})
                        compact_search()
                        return " ".join(spoken)
                    if cancel is not None and cancel.is_set():
                        rollback()
                        return " ".join(spoken)
                    continue

                compact_search()
                return " ".join(spoken)  # end_turn / max_tokens / stop_sequence

            emit("Sorry, that took me too long to work out.")
            return " ".join(spoken)
        except BaseException:
            rollback()
            raise
        finally:
            stats.total_s = time.time() - t0
            log.info("Turn: model=%s first-sentence=%s total=%.2fs calls=%d tools=%s tokens in=%d "
                     "cache-read=%d cache-write=%d out=%d%s",
                     stats.model, f"{stats.first_sentence_s:.2f}s" if stats.first_sentence_s else "-",
                     stats.total_s, stats.api_calls, stats.tools or "-", stats.input_tokens, stats.cache_read,
                     stats.cache_write, stats.output_tokens, " (failover)" if stats.failover else "")
