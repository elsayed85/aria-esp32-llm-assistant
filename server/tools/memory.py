"""Remembering things across conversations: save, look up, forget.

The newest few memories are already in the system prompt every turn (see
:meth:`~server.memory.MemoryStore.prompt_block`), so these tools are for the two things that
can't be: **writing** something down, and **reaching past** the injected handful.

``remember`` is the one that needs a careful description. The failure mode isn't the model
refusing to save things — it's the model saving everything, so the prompt fills with "the user
said hello" and the useful facts get pushed out. Hence a schema that spells out what belongs here
and what doesn't.
"""
from .base import Tool, tool_schema

NOTHING = "You have no saved memories yet."


class MemoryTool(Tool):
    """Base for the three tools sharing the store.

    ``shows_detail = False`` is the one deliberate hole in the dashboard's tool timeline. The
    *call* is drawn like any other — you see that Aria went to her memory and how long it
    took — but the answer is withheld, because a ``recall`` result is a list of facts saved in
    past conversations, and putting those on a screen in the room is a different act from
    replaying what was just said out loud.
    """

    family = "memory"
    shows_detail = False

    def __init__(self, memory):
        self.memory = memory


class RememberTool(MemoryTool):
    name = "remember"
    schema = tool_schema(
        "remember",
        "Save a durable fact about the user so you still know it in future conversations. "
        "Use it for standing preferences, names, routines and constraints — 'drinks tea, not "
        "coffee', 'partner is called Sam', 'works nights on Tuesdays', 'allergic to peanuts'. "
        "Do NOT use it for anything transient (what was just said, the current weather, an "
        "active timer) or for things you can look up. Save one fact per call, phrased as a "
        "short standalone statement that will still make sense with no other context.",
        {"fact": {"type": "string",
                  "description": "One short standalone fact, e.g. 'prefers tea over coffee'."}},
        required=["fact"])

    def preview(self, inp):
        # The fact itself is fair game: the user just said it out loud, and it's already in
        # the transcript drawer. It's the *recall* results that aren't (see MemoryTool).
        fact = (inp.get("fact") or "").strip()
        return "Saving: %s" % fact if fact else "Saving something new"

    def run(self, inp):
        item = self.memory.add(inp.get("fact"))
        if item is None:
            return "What would you like me to remember?"
        return "Saved — I'll remember that."


class RecallTool(MemoryTool):
    name = "recall"
    schema = tool_schema(
        "recall",
        "Search everything you've been asked to remember about the user. The most recent few "
        "are already in your context, so use this to look further back or to answer 'what do "
        "you remember about me?'.",
        {"about": {"type": "string",
                   "description": "Optional words to filter by; omit to list everything."}})

    #: enough to answer the question without flooding the context
    MAX = 20

    def preview(self, inp):
        about = (inp.get("about") or "").strip()
        return "Looking up what I know about %s" % about if about \
            else "Looking through what I know"

    def run(self, inp):
        hits = self.memory.search(inp.get("about"))
        if not hits:
            if not self.memory.items:
                return NOTHING
            return "Nothing saved about that."
        # Numbered because `forget` takes the number, and it's the only unambiguous handle when
        # two memories are worded similarly.
        return "Saved memories: " + "; ".join(
            "number %d, %s" % (i["id"], i["text"]) for i in hits[:self.MAX]) + "."


class ForgetTool(MemoryTool):
    name = "forget"
    schema = tool_schema(
        "forget",
        "Delete a saved memory by its number or by words from it, or 'all' to clear every "
        "saved memory. Only use this when the user asks you to forget something.",
        {"which": {"type": "string"}}, required=["which"])

    EVERYTHING = ("all", "everything")

    def preview(self, inp):
        which = str(inp.get("which") or "").strip().lower()
        return "Forgetting everything I've saved" if which in self.EVERYTHING \
            else "Forgetting “%s”" % which

    def run(self, inp):
        which = str(inp.get("which") or "").strip().lower()
        if which in self.EVERYTHING:
            n = self.memory.clear()
            return "Cleared all %d saved memories." % n if n else NOTHING
        item = self.memory.forget(which)
        if item is None:
            return "I couldn't find a saved memory like that."
        return "Forgotten: %s." % item["text"]


def memory_tools(memory):
    """Every long-term-memory tool, ready to register."""
    return [RememberTool(memory), RecallTool(memory), ForgetTool(memory)]


__all__ = ["MemoryTool", "RememberTool", "RecallTool", "ForgetTool", "memory_tools", "NOTHING"]
