"""What a tool is, and the registry that holds a set of them.

**One tool = one class.** A tool's dispatch name, the schema Claude sees (definition +
description) and the code that runs it are the same object, so there is exactly one place
to read or change any tool. Before this the three lived apart — a schema in a `defs.py`
list, a handler somewhere in the app, and a name in a registration call — and nothing
checked that they agreed.

**One registry = one object.** The app builds the set it wants to offer and hands it to the
:class:`~server.brain.llm.Brain`; a test builds its own with two fakes in it. The registry
used to be a module-level dict, i.e. a process-wide global that every test had to snapshot
and restore.

Handler contract: :meth:`Tool.run` executes **synchronously on the Brain's worker thread**
and returns a plain string — the tool_result content Claude reads back, so it should read
like a short sentence, including when it fails. Blocking is allowed (the thread is ours,
and a download really does take ~20s) but it delays the spoken reply; anything that has to
touch the event loop marshals it (``bus.emit_threadsafe``,
``asyncio.run_coroutine_threadsafe``).

**One tool = one class** extends to how it is *shown*, too: a tool declares its own
:attr:`Tool.family` (which the dashboard turns into a shape and a colour, see
``server/pipeline.py``) and its own :meth:`Tool.preview` (the short phrase the user reads
while it runs). Both live next to the schema and the handler rather than in a lookup table
somewhere else, so a new tool can't ship visually anonymous.
"""
import abc
import traceback

from server.pipeline import DEFAULT_FAMILY, truncate

UNKNOWN_TOOL = "Unknown tool."
# A handler that raises used to abort the whole turn: the exception travelled out of
# Brain.reply through TurnRunner.respond, so the user got silence instead of a reply.
TOOL_FAILED = "The %s tool failed: %s"


def tool_schema(name, description, properties=None, required=()):
    """Build one Anthropic tool block.

    Every client tool needs the same ``{"type": "object", ...}`` scaffolding around its
    arguments, so it's written once here — which also means a new tool can't ship with a
    subtly malformed input schema.
    """
    return {"name": name,
            "description": description,
            "input_schema": {"type": "object",
                             "properties": dict(properties or {}),
                             "required": list(required)}}


def clamp_int(value, lo, hi, default):
    """Coerce a caller-supplied number into ``[lo, hi]``, falling back to ``default``.

    Tool arguments arrive as free-form JSON from a language model, so "60", None, 3.7 and
    1e999 are all things that turn up where an integer was asked for. The dashboard's own
    numeric bodies get the same treatment.
    """
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError, OverflowError):
        return default


class Tool(abc.ABC):
    """One tool Claude can call.

    Subclasses set :attr:`name` and :attr:`schema` and implement :meth:`run`. Collaborators
    (the board, the player, the scheduler…) are constructor arguments — a tool never
    reaches for module state, which is what lets each one be tested with a stub in place of
    the hardware.
    """

    name = None                 # dispatch key; must equal schema["name"]
    schema = None               # the Anthropic tool block handed to the model
    kind = "client"             # "client" = we run it | "server" = Anthropic runs it
    family = DEFAULT_FAMILY     # which group the dashboard draws this as (see pipeline.py)
    offline_msg = "That isn't available right now."

    #: Argument keys to read a preview from, most specific first. The default
    #: :meth:`preview` walks these; a tool with a phrase worth composing overrides the method
    #: instead. Subclasses extend this rather than reimplementing the walk.
    preview_keys = ("query", "track", "text", "fact", "label", "location", "station",
                    "color", "action", "which", "about", "at", "style", "filter")

    #: Whether the tool's *result* may be shown on the dashboard timeline. True for almost
    #: everything — a weather answer or "Played the ding chime" is exactly what you want to
    #: see. False for the memory tools, whose results can surface facts saved months ago that
    #: nobody in the room just mentioned; the call is still drawn, only its answer is withheld.
    shows_detail = True

    def preview(self, inp):
        """A whole phrase describing *this* call, for the caption under the orb.

        Written to stand alone and read as a sentence — "Checking the weather in Cairo", not
        "weather in Cairo" — because the dashboard shows it verbatim. Returning "" is fine and
        falls back to the family's verb (see ``server/pipeline.py``).

        Kept short and stripped at the source: these strings go out to every connected
        browser, and some of them (a ``remember`` fact, a ``speak_text`` phrase) are personal
        by construction.
        """
        for key in self.preview_keys:
            value = inp.get(key)
            if isinstance(value, str) and value.strip():
                return truncate(value)
        return ""

    def available(self):
        """Whether to offer this tool at all right now.

        The gate for optional dependencies (yt-dlp for downloads, Gemini for multilingual
        speech): while it's False the tool is left out of the list Claude sees, and a call
        that somehow arrives anyway answers :attr:`offline_msg` instead of failing.
        """
        return True

    @abc.abstractmethod
    def run(self, inp):
        """Handle one call and return the tool_result string. ``inp`` is always a dict."""

    def __repr__(self):
        return "<%s %s>" % (type(self).__name__, self.name)


class ServerTool(Tool):
    """A tool Anthropic runs on its own side (``web_search``).

    Results come back inline — the Brain loop resends on ``pause_turn`` — so there is no
    local handler and dispatch never reaches :meth:`run`.
    """

    kind = "server"

    def run(self, inp):
        raise NotImplementedError("%s runs on Anthropic's side" % self.name)


class FunctionTool(Tool):
    """A tool wrapped around a plain callable.

    For tests (a fake tool in one line) and for anything that has to build a tool at
    runtime. Shipped tools are proper subclasses, so their schema and handler stay
    together.
    """

    def __init__(self, name, schema, handler=None, kind="client",
                 available=None, offline_msg=None, family=DEFAULT_FAMILY):
        self.name = name
        self.schema = schema
        self.kind = kind
        self.family = family
        self._handler = handler
        self._available = available
        if offline_msg is not None:
            self.offline_msg = offline_msg

    def available(self):
        return True if self._available is None else bool(self._available())

    def run(self, inp):
        return self._handler(inp)


class ToolRegistry:
    """The tools one Brain may call, and the one dispatcher.

    ``debug`` is the app's trace hook; tool failures are always reported on it *and* as a
    traceback on stderr, because a tool that quietly answers "it failed" every time would
    otherwise look like the model behaving oddly.

    ``activity`` is the dashboard's narrator. Every tool in the process funnels through the
    one :meth:`dispatch` below, so instrumenting it here is what makes all twenty-five
    visible without touching a single handler — and means a tool added later is visible the
    day it ships. Optional, and inert by default, so a registry built in a test emits nothing.
    """

    def __init__(self, *tools, **kwargs):
        self._debug = kwargs.pop("debug", None) or (lambda msg: None)
        self._activity = kwargs.pop("activity", None)
        if kwargs:
            raise TypeError("unexpected keyword arguments: %s" % ", ".join(kwargs))
        self._tools = {}
        self._calls = 0                  # fallback ids, for a dispatch with no tool_use id
        self.add(*tools)

    def add(self, *tools):
        """Register tools, replacing any of the same name. Returns self, so a whole
        registry can be built in one expression."""
        for tool in tools:
            schema_name = (tool.schema or {}).get("name")
            if not tool.name:
                raise ValueError("%r has no name" % tool)
            if schema_name != tool.name:
                # Otherwise the model calls the schema's name and we dispatch on the
                # class's: the tool is silently unreachable.
                raise ValueError("%s: schema name %r doesn't match tool name %r"
                                 % (type(tool).__name__, schema_name, tool.name))
            self._tools[tool.name] = tool
        return self

    def get(self, name):
        return self._tools.get(name)

    def all(self):
        return list(self._tools.values())

    def names(self):
        return list(self._tools)

    def family_of(self, name):
        """Which family the dashboard should draw ``name`` as.

        Tolerant of a name that isn't registered: the Brain looks this up straight off the
        model's stream, and a tool the model hallucinates should still be drawn (as a generic
        one) rather than crashing the reporting path on the way to a clean "Unknown tool."
        """
        tool = self._tools.get(name)
        return tool.family if tool is not None else DEFAULT_FAMILY

    def __len__(self):
        return len(self._tools)

    def __contains__(self, name):
        return name in self._tools

    def __iter__(self):
        return iter(self._tools.values())

    def schemas(self):
        """The tool list handed to Claude — availability-gated, so an optional tool
        (add_to_library with no yt-dlp) simply isn't offered rather than being offered
        and then apologising."""
        return [t.schema for t in self._tools.values() if t.available()]

    def dispatch(self, name, inp, call_id=None):
        """Route one tool_use block to its tool and return the tool_result string.

        Never raises: an unknown name, an unavailable tool and a handler that blows up all
        come back as something Claude can say out loud. A raising handler used to travel
        out of the turn, and the user heard nothing at all.

        ``call_id`` is the model's own ``tool_use`` block id, which is what lets the dashboard
        pair this execution with the "Claude is writing a call to X" event it already drew
        from the stream. It's optional — a direct dispatch (a test, a future caller with no
        block to point at) gets a synthetic one rather than being refused.

        Reported to :class:`~server.pipeline.Activity` around the call, including the two
        non-answers: an unavailable tool still gets a running/failed pair, because from the
        user's side the model *did* try to use it and "nothing happened" is the one thing the
        dashboard should never show.

        The reported ``ok`` means **the handler ran**, not that the answer was good news: a
        tool's whole contract is to return a sentence even when it failed ("The device isn't
        reachable right now"), and that sentence is a successful return, not an exception.
        Which is why the text rides along as the detail — that, not the flag, is where "it
        didn't work" is legible.
        """
        tool = self._tools.get(name)
        if tool is None or tool.kind == "server":
            return UNKNOWN_TOOL          # server tools answer inline via pause_turn
        call_id = call_id or self._next_id(name)
        if not tool.available():
            self._report(tool, call_id, "")
            return self._finish(tool, call_id, False, tool.offline_msg)
        inp = inp or {}
        self._report(tool, call_id, self._preview(tool, inp))
        try:
            return self._finish(tool, call_id, True, tool.run(inp))
        except Exception as e:
            self._debug("[TOOL] %s failed: %r" % (name, e))
            traceback.print_exc()
            return self._finish(tool, call_id, False, TOOL_FAILED % (name, str(e)[:160]))

    # ---- narration (all inert when no activity was wired in) ----
    def _next_id(self, name):
        self._calls += 1
        return "%s#%d" % (name, self._calls)

    def _preview(self, tool, inp):
        """The tool's own short description of this call — never at the cost of the call
        itself, so a preview that raises is simply not shown."""
        try:
            return tool.preview(inp)
        except Exception:
            return ""

    def _report(self, tool, call_id, label):
        if self._activity is not None:
            self._activity.tool_running(call_id, tool.name, tool.family, label)

    def _finish(self, tool, call_id, ok, result):
        if self._activity is not None:
            self._activity.tool_done(call_id, tool.name, tool.family, ok=ok,
                                     detail=result if tool.shows_detail else "")
        return result


__all__ = ["Tool", "ServerTool", "FunctionTool", "ToolRegistry",
           "tool_schema", "clamp_int", "UNKNOWN_TOOL", "TOOL_FAILED"]
