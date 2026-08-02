"""end_call — hang up the hands-free call, after the sign-off is spoken.

This is the one tool whose effect is deliberately *deferred*: it doesn't end the call, it
asks for it. The call loop hangs up once the reply has played, so "goodbye, talk later" is
actually heard instead of being cut off mid-word by the socket closing.

Claude is told to use it proactively when a conversation has clearly finished, which is what
makes a call end naturally rather than sitting there listening to an empty room.
"""
from .base import Tool, tool_schema


class EndCallTool(Tool):
    name = "end_call"
    schema = tool_schema(
        "end_call",
        "End the current hands-free call and hang up. Use this when the user asks to hang "
        "up, end the call, stop, or says goodbye — AND proactively, on your own, when the "
        "conversation has clearly wrapped up and there is nothing more to discuss (e.g. "
        "after a closing 'thanks, that's all' or once the task is done). Keep your spoken "
        "reply a short, natural sign-off; the device plays it and then hangs up. Only works "
        "during an active call; harmless otherwise.")

    family = "call"

    def preview(self, inp):
        return "Wrapping up the call"

    def __init__(self, call):
        self.call = call

    def run(self, inp):
        if not self.call.request_hangup():
            return "There's no active call right now, so there's nothing to hang up."
        return "Okay — say a short goodbye; I'll hang up right after."


__all__ = ["EndCallTool"]
