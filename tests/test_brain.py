"""Brain tests against a scripted fake Claude (no network)."""
import threading
import unittest
from types import SimpleNamespace as NS

import anthropic
import httpx2

from assistant.brain import SILENT, Brain


def text_block(t):
    return NS(type="text", text=t)


def tool_block(name, inp, id_="tu_1"):
    return NS(type="tool_use", name=name, input=inp, id=id_)


def msg(blocks, stop="end_turn", stop_details=None):
    return NS(content=blocks, stop_reason=stop, stop_details=stop_details,
              usage=NS(input_tokens=10, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0))


class FakeStream:
    def __init__(self, message, chunks, on_event=None):
        self.message, self.chunks, self.on_event = message, chunks, on_event

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        for b in self.message.content:
            yield NS(type="content_block_start", content_block=NS(type=b.type))
            if b.type == "text":
                for c in self.chunks.get(id(b), [b.text]):
                    if self.on_event:
                        self.on_event()
                    yield NS(type="text", text=c)

    def get_final_message(self):
        return self.message


class FakeClient:
    """Each script entry: a message (streamed), or an Exception to raise for that call."""

    def __init__(self, script, chunks=None, on_event=None):
        self.script = list(script)
        self.calls = []
        self.chunks = chunks or {}
        self.on_event = on_event
        self.messages = self

    def stream(self, **kw):
        self.calls.append({**kw, "messages": list(kw["messages"])})  # the real SDK serialises at call time
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return FakeStream(item, self.chunks, self.on_event)


class FakeToolBox:
    def __init__(self):
        self.ran = []

    def specs(self):
        return [{"name": "set_timer", "description": "", "input_schema": {"type": "object"}},
                {"name": "get_weather", "description": "", "input_schema": {"type": "object"}}]

    def terminal_tools(self):
        return {"set_timer"}

    def extra_rules(self):
        return ""

    def run(self, name, args):
        self.ran.append(name)
        if name == "set_timer":
            return {"ok": True, "speak": "Five minute timer, starting now."}
        return {"ok": True, "temp_c": 28}


def cfg(fallback="claude-sonnet-5-5", history=16):
    return NS(
        assistant=NS(name="Alexa", city="Bengaluru", region="Karnataka", country="IN", conversation_timeout_s=180),
        llm=NS(model="claude-opus-5-5", fallback_model=fallback, effort="low", max_tokens=1024,
               web_search_tool="web_search_20250305", web_search_max_uses=2, history_messages=history),
    )


def api_error(cls, status):
    req = httpx2.Request("POST", "https://x/v1/messages")
    return cls(message="boom", response=httpx2.Response(status, request=req), body=None)


class BrainTests(unittest.TestCase):
    def make(self, script, **kw):
        tb = FakeToolBox()
        client = FakeClient(script, **{k: v for k, v in kw.items() if k in ("chunks", "on_event")})
        b = Brain(cfg(**{k: v for k, v in kw.items() if k in ("fallback", "history")}), tb, client=client)
        return b, client, tb

    def test_streams_sentences_and_keeps_prompt_stable(self):
        m1 = msg([text_block("It's sunny. Twenty eight degrees!")])
        b, client, _ = self.make([m1, msg([text_block("You're welcome.")])],
                                 chunks={})
        said = []
        reply = b.ask("weather?", on_sentence=said.append, context="Local time X")
        self.assertEqual(said, ["It's sunny.", "Twenty eight degrees!"])
        self.assertEqual(reply, "It's sunny. Twenty eight degrees!")
        b.ask("thanks", on_sentence=said.append, context="Local time Y")
        c1, c2 = client.calls
        self.assertEqual(c1["system"], c2["system"])          # frozen -> prompt cache + thinking stay valid
        self.assertEqual(c1["tools"], c2["tools"])
        self.assertEqual(c1["output_config"], {"effort": "low"})
        self.assertEqual(c2["messages"][0]["content"][0]["text"], "[context] Local time X")
        self.assertTrue(any(t.get("type") == "web_search_20250305" for t in c1["tools"]))

    def test_terminal_tool_shortcut_skips_second_call(self):
        b, client, tb = self.make([msg([tool_block("set_timer", {"seconds": 300})], stop="tool_use")])
        said = []
        b.ask("5 minute timer", on_sentence=said.append)
        self.assertEqual(said, ["Five minute timer, starting now."])
        self.assertEqual(len(client.calls), 1)
        self.assertEqual([m["role"] for m in b.history], ["user", "assistant", "user", "assistant"])

    def test_in_character_say_line_is_spoken_without_a_second_call(self):
        tu = tool_block("set_timer", {"seconds": 300, "say": "Five minutes, starting now. Don't let the maggi win."})
        b, client, tb = self.make([msg([tu], stop="tool_use")])
        said = []
        b.ask("set a timer for five minutes for my maggi because I always forget it and it burns", on_sentence=said.append)
        self.assertEqual(" ".join(said), "Five minutes, starting now. Don't let the maggi win.")
        self.assertEqual(len(client.calls), 1)  # long request, but Claude said everything in its line

    def test_say_comes_before_the_real_result_for_lookups(self):
        b, _, _ = self.make([msg([tool_block("play_music", {"query": "kesariya", "say": "Ooh, good pick."})],
                                 stop="tool_use")])
        b.terminal = {"play_music"}
        b.toolbox.run = lambda name, args: {"ok": True, "speak": "Playing Kesariya by Arijit Singh."}
        said = []
        b.ask("play kesariya", on_sentence=said.append)
        self.assertEqual(" ".join(said), "Ooh, good pick. Playing Kesariya by Arijit Singh.")

    def test_compound_request_gets_a_real_answer(self):
        two_tools = msg([tool_block("set_timer", {"seconds": 300}, "a"), tool_block("set_timer", {"seconds": 60}, "b")],
                        stop="tool_use")
        b, client, tb = self.make([two_tools, msg([text_block("Both timers are set, and it's 2:19 AM.")])])
        said = []
        b.ask("set a 5 minute timer and a 1 minute timer and tell me the time", on_sentence=said.append)
        self.assertEqual(said, ["Both timers are set, and it's 2:19 AM."])
        self.assertEqual(len(client.calls), 2)

    def test_shortcut_off_lets_claude_speak(self):
        b, client, tb = self.make([msg([tool_block("set_timer", {"seconds": 300})], stop="tool_use"),
                                   msg([text_block("Done, and it's sunny.")])])
        said = []
        b.ask("routine", on_sentence=said.append, shortcut=False)
        self.assertEqual(said, ["Done, and it's sunny."])
        self.assertEqual(len(client.calls), 2)

    def test_tool_loop_then_answer(self):
        b, client, tb = self.make([msg([tool_block("get_weather", {})], stop="tool_use"),
                                   msg([text_block("28 degrees and sunny.")])])
        said = []
        b.ask("weather", on_sentence=said.append)
        self.assertEqual(said, ["28 degrees and sunny."])
        self.assertEqual(tb.ran, ["get_weather"])
        self.assertEqual(client.calls[1]["messages"][-1]["content"][0]["type"], "tool_result")

    def test_silent(self):
        b, _, _ = self.make([msg([text_block(SILENT)])])
        said = []
        self.assertEqual(b.ask("blah tv noise", on_sentence=said.append), "")
        self.assertEqual(said, [])

    def test_failover_on_overload(self):
        b, client, _ = self.make([api_error(anthropic.InternalServerError, 529), msg([text_block("Hi there.")])])
        said = []
        b.ask("hello", on_sentence=said.append)
        self.assertEqual(said, ["Hi there."])
        self.assertEqual([c["model"] for c in client.calls], ["claude-opus-5-5", "claude-sonnet-5-5"])
        self.assertTrue(b.last_stats.failover)

    def test_no_failover_when_disabled(self):
        b, _, _ = self.make([api_error(anthropic.InternalServerError, 500)], fallback="")
        with self.assertRaises(anthropic.InternalServerError):
            b.ask("hello")
        self.assertEqual(b.history, [])  # rolled back

    def test_refusal_retries_on_fallback(self):
        refused = msg([], stop="refusal", stop_details=NS(category="cyber"))
        b, client, _ = self.make([refused, msg([text_block("Here you go.")])])
        said = []
        b.ask("q", on_sentence=said.append)
        self.assertEqual(said, ["Here you go."])
        self.assertEqual(client.calls[1]["model"], "claude-sonnet-5-5")

    def test_refusal_everywhere(self):
        refused = msg([], stop="refusal", stop_details=NS(category="cyber"))
        b, _, _ = self.make([refused, refused])
        said = []
        b.ask("q", on_sentence=said.append)
        self.assertEqual(said, ["Sorry, I can't help with that one."])
        self.assertEqual(b.history, [])

    def test_cancel_mid_stream_rolls_back_but_keeps_what_was_said(self):
        cancel = threading.Event()
        n = {"i": 0}

        def on_event():
            n["i"] += 1
            if n["i"] == 3:
                cancel.set()

        long = text_block("First sentence here. Second one. Third one.")
        b, _, _ = self.make([msg([long])], chunks={id(long): ["First sentence here. ", "Second one. ", "Third one."]},
                            on_event=on_event)
        said = []
        b.ask("tell me a story", on_sentence=said.append, cancel=cancel)
        self.assertEqual(said, ["First sentence here.", "Second one."])
        self.assertEqual(b.history[-1]["content"][0]["text"], "First sentence here. Second one.")
        self.assertEqual([m["role"] for m in b.history], ["user", "assistant"])

    def test_trim_cuts_at_user_turn_and_drops_thinking(self):
        script = [msg([NS(type="thinking", thinking="", signature="s"), text_block(f"Reply {i}.")]) for i in range(6)]
        b, client, _ = self.make(script, history=4)
        for i in range(6):
            b.ask(f"q{i}")
        last = client.calls[-1]["messages"]
        self.assertEqual(last[0]["role"], "user")
        self.assertLessEqual(len(last), 5)
        for m in last:
            if m["role"] == "assistant":
                self.assertFalse(any(getattr(x, "type", None) == "thinking" for x in m["content"]))

    def test_web_search_turn_is_compacted(self):
        searched = msg([NS(type="server_tool_use", name="web_search", id="s1", input={"query": "score"}),
                        NS(type="web_search_tool_result", tool_use_id="s1", content=[]),
                        text_block("India won by six wickets.")])
        b, client, _ = self.make([searched, msg([text_block("Kohli made 100.")])])
        b.ask("score?")
        self.assertEqual([m["role"] for m in b.history], ["user", "assistant"])
        self.assertEqual(b.history[1]["content"], [{"type": "text", "text": "India won by six wickets."}])
        b.ask("who starred?")
        self.assertEqual(len(client.calls[1]["messages"]), 3)

    def test_text_blocks_are_joined_with_spaces(self):
        b, _, _ = self.make([msg([text_block("India won"), text_block("by six wickets.")])])
        said = []
        b.ask("score", on_sentence=said.append)
        self.assertEqual(said, ["India won by six wickets."])


if __name__ == "__main__":
    unittest.main()
