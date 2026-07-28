"""The LLM: a bounded tool-use loop, conversation memory, and the delivery cue.

Runs **synchronously on a worker thread** (the caller uses ``asyncio.to_thread``), which is
also the contract every tool handler is written against.
"""
import datetime
import re
import time

import anthropic

# The model marks the start of its spoken reply with ((a delivery cue)) — a short tone note
# that drives the TTS voice. Bounded length so a stray "((" in real prose isn't eaten.
CUE = re.compile(r"\(\((.{1,60}?)\)\)\s*")

FALLBACK_REPLY = "Sorry, I got a little tangled up there."
OFFLINE_REPLY = "I can't reach the network right now — please try again in a moment."
OFFLINE_DELIVERY = "apologetic and brief"


class Brain:
    """One turn of thinking, with memory.

    Tool rounds run on a **local** message list; only the clean user text and the final
    reply are kept in ``history``, so tool_use/tool_result plumbing and server-tool blocks
    never accumulate in the transcript.
    """

    def __init__(self, client, tools, states, model, max_tokens, tool_rounds,
                 system, default_delivery, tz, city, max_turns=20, debug=None, memory=None):
        self.client = client
        self.tools = tools
        self.states = states
        self.model = model
        self.max_tokens = max_tokens
        self.tool_rounds = tool_rounds
        self.system = system
        self.default_delivery = default_delivery
        self.tz = tz
        self.city = city
        self.max_turns = max_turns
        self._debug = debug or (lambda msg: None)
        self.history = []
        # Long-term memory, which is a different thing from `history` below: durable facts about
        # the user rather than a transcript. Optional, so a Brain can still be built without one.
        self.memory = memory

    # ---------- memory ----------
    def forget(self):
        """Start a new conversation (BOOT button / dashboard reset).

        Clears the *transcript* only. What the assistant knows about you is not part of this
        conversation and survives — otherwise the BOOT button would silently be a factory reset,
        and "start a new conversation" would mean "forget who I am".
        """
        self.history.clear()

    def _remember(self, text, reply):
        """Append the turn, then bound the transcript.

        History used to grow for the life of the process: a long session paid rising cost
        and latency on every turn and would eventually be rejected outright once the
        context filled. Trimmed in whole turns, so the list always starts with a user
        message — the API requires that.
        """
        self.history.append({"role": "user", "content": text})
        self.history.append({"role": "assistant", "content": reply})
        excess = len(self.history) - 2 * self.max_turns
        if excess > 0:
            del self.history[:excess]

    # ---------- prompt ----------
    def system_prompt(self):
        """The system prompt, a live clock line, and the newest long-term memories.

        All rebuilt every turn. Without the clock the model has no idea what "now" is, which it
        needs for "in a minute", "an hour from now", "set an alarm for the morning". The memories
        are injected rather than left to the ``recall`` tool because a fact the model has to
        remember to go and look up is a fact it will forget to use.
        """
        prompt = self.system
        try:
            from zoneinfo import ZoneInfo
            now = datetime.datetime.now(ZoneInfo(self.tz))
            stamp = now.strftime("%A, %B %d %Y, %I:%M %p").replace(" 0", " ")
            prompt += (" Right now it is %s in %s (%s); use this as the current "
                       "local time whenever you need to know 'now'." % (stamp, self.city, self.tz))
        except Exception:
            pass
        if self.memory is not None:
            prompt += self.memory.prompt_block()
        return prompt

    # ---------- one turn ----------
    def reply(self, text):
        """Run the tool-use loop and return ``(reply, delivery_cue)``."""
        delivery = self.default_delivery
        messages = self.history + [{"role": "user", "content": text}]
        reply = FALLBACK_REPLY
        using_tools = False          # ring goes orange while a tool / web search runs
        try:
            for round_no in range(self.tool_rounds):     # bounded: never loop forever
                response = self._ask(messages)
                self._debug("[CLAUDE] round %d stop=%s" % (round_no, response.stop_reason))
                if response.stop_reason in ("pause_turn", "tool_use") and not using_tools:
                    using_tools = True
                    self.states.set_threadsafe("tool")
                if response.stop_reason == "pause_turn":
                    # A server-side tool (web search) paused the turn; resend to continue.
                    messages.append({"role": "assistant", "content": response.content})
                    continue
                if response.stop_reason == "tool_use":
                    messages.extend(self._run_tools(response))
                    continue
                reply, delivery = self._finish(response, delivery)
                break
        except anthropic.APIError as e:
            # No or poor uplink (timeout, connection, 5xx). Fail fast with something we can
            # actually speak instead of hanging on SDK retries, and don't persist the dead
            # turn to memory.
            self._debug("[CLAUDE] api error: %r" % e)
            return OFFLINE_REPLY, OFFLINE_DELIVERY
        finally:
            if using_tools:
                self.states.set_threadsafe("thinking")   # back to amber after tools
        self._remember(text, reply)
        return reply, delivery

    def _ask(self, messages):
        started = time.time()
        response = self.client.messages.create(
            model=self.model, max_tokens=self.max_tokens,
            system=self.system_prompt(), messages=messages, tools=self.tools.schemas())
        self._debug("[CLAUDE]   api=%.1fs" % (time.time() - started))
        return response

    def _run_tools(self, response):
        """Execute every client tool the model asked for; return the messages to append."""
        calls = [b for b in response.content if b.type == "tool_use"]
        started = time.time()
        results = [{"type": "tool_result", "tool_use_id": b.id,
                    "content": self.tools.dispatch(b.name, b.input or {})} for b in calls]
        self._debug("[CLAUDE]   tools=%s exec=%.1fs"
                    % ([b.name for b in calls], time.time() - started))
        return [{"role": "assistant", "content": response.content},
                {"role": "user", "content": results}]

    def _finish(self, response, delivery):
        """Extract the spoken text and its delivery cue from a final response."""
        text = "".join(b.text for b in response.content if b.type == "text").strip()
        reply = text or FALLBACK_REPLY
        # The cue marks the start of the spoken reply. After a server tool the model may
        # emit filler before it, so search anywhere and drop everything up to it.
        m = CUE.search(reply)
        if m:
            delivery = m.group(1).strip()
            reply = reply[m.end():].strip()
        return reply, delivery


__all__ = ["Brain", "CUE", "FALLBACK_REPLY", "OFFLINE_REPLY", "OFFLINE_DELIVERY"]
