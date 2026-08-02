"""The LLM: a bounded tool-use loop, conversation memory, and the delivery cue.

Runs **synchronously on a worker thread** (the caller uses ``asyncio.to_thread``), which is
also the contract every tool handler is written against.
"""
import datetime
import re
import time

import anthropic

from server.audio.dsp import split_sentences

# The model marks the start of its spoken reply with ((a delivery cue)) — a short tone note
# that drives the TTS voice. Bounded length so a stray "((" in real prose isn't eaten.
CUE = re.compile(r"\(\((.{1,60}?)\)\)\s*")

FALLBACK_REPLY = "Sorry, I got a little tangled up there."
OFFLINE_REPLY = "I can't reach the network right now — please try again in a moment."
OFFLINE_DELIVERY = "apologetic and brief"

#: How far into a streamed reply we keep waiting for a delivery cue before deciding there
#: isn't one. The cue is emitted first when it's emitted at all, so anything past this is prose.
CUE_GRACE_CHARS = 80


class FirstSentence:
    """Watches a streaming reply and reports its first complete sentence, once.

    This is what buys the latency: the caller can start synthesising speech for sentence one
    while the model is still writing sentence three. Nothing else about the reply is streamed
    out, deliberately — the board re-pre-buffers ~0.4 s at the start of every playback (see
    ``Speech.plan``), so speaking sentence-by-sentence would trade one wait at the start for an
    audible gap before every sentence. Two clips, with the first one started early, is the shape
    that actually sounds better.

    Two things gate the report:

    * **the delivery cue.** ``((warm and brief))`` marks the start of the spoken reply, and TTS
      needs the cue *before* it can synthesise anything, so nothing is reported until the cue has
      been seen (or enough prose has gone by to prove there isn't one).
    * **tool use.** If the model opens a tool call in this message, whatever text came first was
      preamble, not the answer — so reporting stops. Without this, "let me check that" could be
      spoken as though it were the reply.
    """

    def __init__(self, on_sentence):
        self.on_sentence = on_sentence
        self.buffer = ""
        self.delivery = None
        self.spoken_from = None      # index in `buffer` where the spoken reply starts
        self.reported = False
        self.disabled = False

    def disable(self):
        """A tool call started: stop looking. Anything buffered was preamble."""
        self.disabled = True

    def feed(self, delta):
        """Absorb one text delta and report the first sentence if it's now complete."""
        if self.disabled or self.reported:
            return
        self.buffer += delta
        if self.spoken_from is None:
            m = CUE.search(self.buffer)
            if m:
                self.delivery = m.group(1).strip()
                self.spoken_from = m.end()
            elif len(self.buffer) < CUE_GRACE_CHARS and "((" not in self.buffer:
                return               # might still be coming
            elif "((" in self.buffer:
                return               # a cue is open but unterminated: wait for the ))
            else:
                self.spoken_from = 0  # no cue in this reply; the default delivery applies
        body = self.buffer[self.spoken_from:]
        # split_sentences merges short fragments, so ">1 chunk" means chunk 0 is genuinely
        # finished rather than "Dr." having been mistaken for a sentence end.
        chunks = split_sentences(body)
        if len(chunks) > 1:
            self.reported = True
            self.on_sentence(chunks[0], self.delivery)


class Brain:
    """One turn of thinking, with memory.

    Tool rounds run on a **local** message list; only the clean user text and the final
    reply are kept in ``history``, so tool_use/tool_result plumbing and server-tool blocks
    never accumulate in the transcript.
    """

    def __init__(self, client, tools, states, model, max_tokens, tool_rounds,
                 system, default_delivery, tz, city, max_turns=20, debug=None, memory=None,
                 activity=None):
        self.client = client
        self.tools = tools
        self.states = states
        # The dashboard's narrator. Optional and inert by default (see server/pipeline.py), so
        # a Brain built in a test reports to nobody.
        self.activity = activity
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
    def reply(self, text, on_sentence=None, on_delta=None):
        """Run the tool-use loop and return ``(reply, delivery_cue)``.

        ``on_sentence(sentence, delivery)`` fires at most once, the moment the reply's first
        sentence is complete — the caller uses it to start text-to-speech while the model is
        still writing. ``on_delta(text)`` fires for every streamed fragment, which is what lets
        the dashboard show the reply appearing for real instead of animating it afterwards.

        Both are optional, and passing neither takes the original non-streaming path. Both are
        called on **this** thread (the caller's worker thread), so they must not block.
        """
        delivery = self.default_delivery
        messages = self.history + [{"role": "user", "content": text}]
        said = ""                    # the newest thing the model has actually said, any round
        using_tools = False          # ring goes orange while a tool / web search runs
        think = self._step("think")
        tools_step = None            # opened the first round a tool appears, closed at the end
        round_no = -1                # so the step below can report 0 rounds for tool_rounds=0
        try:
            for round_no in range(self.tool_rounds):     # bounded: never loop forever
                response = self._ask(messages, on_sentence, on_delta)
                self._debug("[CLAUDE] round %d stop=%s" % (round_no, response.stop_reason))
                if response.stop_reason in ("pause_turn", "tool_use") and not using_tools:
                    using_tools = True
                    tools_step = self._step("tools")
                    self.states.set_threadsafe("tool")
                # Every round's text is kept, not just the last one's. The model routinely puts
                # its whole spoken reply in the SAME message as a tool call — end_call is the
                # clearest case, since its own description asks for a sign-off there — and then
                # has nothing to add once the tool result comes back. Keeping only the final
                # round meant that turn ended with an empty response and the apology below, so
                # "goodbye, talk soon" became "sorry, I got a little tangled up there".
                spoken, delivery = self._spoken(response, delivery)
                if spoken:
                    said = spoken
                if response.stop_reason == "pause_turn":
                    # A server-side tool (web search) paused the turn; resend to continue.
                    messages.append({"role": "assistant", "content": response.content})
                    continue
                if response.stop_reason == "tool_use":
                    messages.extend(self._run_tools(response))
                    continue
                break
        except anthropic.APIError as e:
            # No or poor uplink (timeout, connection, 5xx). Fail fast with something we can
            # actually speak instead of hanging on SDK retries, and don't persist the dead
            # turn to memory.
            self._debug("[CLAUDE] api error: %r" % e)
            self._step_end("think", think, rounds=0, offline=True)
            return OFFLINE_REPLY, OFFLINE_DELIVERY
        finally:
            if using_tools:
                self._step_end("tools", tools_step)
                self.states.set_threadsafe("thinking")   # back to amber after tools
        # The apology is the true last resort: the model said nothing at all this turn, in any
        # round. Anything it did say — even a "let me check that" left stranded by a tool round
        # that never produced a follow-up — is closer to an answer than an apology is.
        reply = said or FALLBACK_REPLY
        self._step_end("think", think, rounds=round_no + 1, tools=using_tools)
        self._remember(text, reply)
        return reply, delivery

    # ---------- narration ----------
    def _step(self, name):
        """Open a pipeline step, or None when nothing is listening."""
        return None if self.activity is None else self.activity.step_start(name)

    def _step_end(self, name, token, **meta):
        if self.activity is not None and token is not None:
            self.activity.step_end(name, token, **meta)

    def _tool_decided(self, block):
        """Report a tool call the moment the model starts writing it.

        This is a full round-trip earlier than the handler running, and for ``web_search`` it
        is the *only* local signal there is — that tool executes on Anthropic's side and never
        reaches the dispatcher, so without this the one tool most likely to take five seconds
        would be the one tool the dashboard couldn't show.
        """
        if self.activity is None:
            return
        name = getattr(block, "name", None)
        if name:
            self.activity.tool_decided(getattr(block, "id", None) or name, name,
                                       self.tools.family_of(name))

    def _ask(self, messages, on_sentence=None, on_delta=None):
        started = time.time()
        if on_sentence is None and on_delta is None:
            response = self.client.messages.create(
                model=self.model, max_tokens=self.max_tokens,
                system=self.system_prompt(), messages=messages, tools=self.tools.schemas())
        else:
            response = self._ask_streaming(messages, on_sentence, on_delta)
        self._debug("[CLAUDE]   api=%.1fs" % (time.time() - started))
        return response

    def _ask_streaming(self, messages, on_sentence, on_delta):
        """Same request, consumed as a stream so the first sentence can leave early.

        Falls back to the blocking call if the SDK has no ``messages.stream`` — the streamed and
        unstreamed paths return the same final message object, so nothing downstream can tell
        which one ran, and a scripted test client keeps working.
        """
        if not hasattr(self.client.messages, "stream"):
            return self.client.messages.create(
                model=self.model, max_tokens=self.max_tokens,
                system=self.system_prompt(), messages=messages, tools=self.tools.schemas())
        watcher = FirstSentence(on_sentence) if on_sentence else None
        with self.client.messages.stream(
                model=self.model, max_tokens=self.max_tokens,
                system=self.system_prompt(), messages=messages,
                tools=self.tools.schemas()) as stream:
            for event in stream:
                kind = getattr(event, "type", None)
                if kind == "content_block_start":
                    block_type = getattr(event.content_block, "type", None)
                    # "tool_use" is ours to run; "server_tool_use" is web_search, running on
                    # Anthropic's side. Both are worth drawing; only the first stops the
                    # first-sentence watcher, because only the first means the text so far
                    # was preamble to a call we're about to make.
                    if block_type in ("tool_use", "server_tool_use"):
                        self._tool_decided(event.content_block)
                    if block_type == "tool_use" and watcher:
                        watcher.disable()
                elif kind == "content_block_delta":
                    delta = getattr(event.delta, "text", None)
                    if delta is None:
                        continue                   # a tool-input JSON delta, not prose
                    if watcher:
                        watcher.feed(delta)
                    if on_delta:
                        on_delta(delta)
            return stream.get_final_message()

    def _run_tools(self, response):
        """Execute every client tool the model asked for; return the messages to append."""
        calls = [b for b in response.content if b.type == "tool_use"]
        started = time.time()
        # The block id is threaded through so the dashboard can pair this execution with the
        # "Claude is writing a call to X" event it already drew off the stream — otherwise two
        # calls to the same tool in one round would be indistinguishable.
        results = [{"type": "tool_result", "tool_use_id": b.id,
                    "content": self.tools.dispatch(b.name, b.input or {}, call_id=b.id)}
                   for b in calls]
        self._debug("[CLAUDE]   tools=%s exec=%.1fs"
                    % ([b.name for b in calls], time.time() - started))
        return [{"role": "assistant", "content": response.content},
                {"role": "user", "content": results}]

    def _spoken(self, response, delivery):
        """The spoken text in one response, and the delivery cue in force after it.

        Returns ``("", delivery)`` when the response has no prose at all — a pure tool call, or
        a turn the model ended without saying anything. The caller decides what an empty round
        means; that judgement doesn't belong in here.

        The cue is carried out as well as in because it applies to the whole turn: the model
        emits it once, and it is just as likely to arrive in front of a tool call as in front of
        the reply itself.
        """
        text = "".join(b.text for b in response.content if b.type == "text").strip()
        # The cue marks the start of the spoken reply. After a server tool the model may
        # emit filler before it, so search anywhere and drop everything up to it.
        m = CUE.search(text)
        if m:
            delivery = m.group(1).strip()
            text = text[m.end():].strip()
        return text, delivery


__all__ = ["Brain", "FirstSentence", "CUE", "CUE_GRACE_CHARS", "FALLBACK_REPLY",
           "OFFLINE_REPLY", "OFFLINE_DELIVERY"]
