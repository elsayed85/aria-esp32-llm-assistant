"""speak_text — say something out loud in any language, in a Gemini voice.

The reply itself is spoken by the OpenAI voice, which is English-shaped; this tool exists so
"how do you say good morning in Japanese?" is answered *in* Japanese, on the speaker. Claude
does the translating and passes the finished words; Gemini only voices them.

The clip is generated here but **queued**, not played: it goes out right after the spoken
reply, under the same turn's lease, so the two don't fight for the half-duplex board.
"""
from server.audio.convert import to_board_wav
from server.audio.scratch import discard, scratch

from .base import Tool, tool_schema
from .device import NO_DEVICE

VOICES = ("Kore", "Puck", "Charon", "Zephyr", "Aoede", "Fenrir", "Leda", "Orus",
          "Callirrhoe")
BUSY = "The device is busy playing something — try again in a moment."
NO_VOICE = "Multilingual voice isn't available right now."


class SpeakTextTool(Tool):
    name = "speak_text"
    schema = tool_schema(
        "speak_text",
        "Speak a phrase out loud on the device in ANY language using a natural Gemini "
        "voice — Arabic, German, French, Japanese, and more. Provide 'text' already "
        "written in the target language (you do the translating; the voice just reads it). "
        "Use this whenever the user asks you to say, speak, or pronounce something in "
        "another language, or wants it in a different voice. It plays right after your "
        "spoken reply.",
        {"text": {"type": "string",
                  "description": "Exact words to speak, in the target language."},
         "voice": {"type": "string",
                   "description": "Optional Gemini voice: %s." % ", ".join(VOICES)},
         "style": {"type": "string",
                   "description": "Optional delivery note, e.g. 'cheerful', 'slow and "
                                  "clear'."}},
        required=["text"])

    family = "speech"
    offline_msg = NO_VOICE

    def preview(self, inp):
        # The words themselves — this tool exists to say something in another language, and
        # seeing the phrase written while it's synthesised is half the point of the feature.
        text = (inp.get("text") or "").strip()
        return "Voicing “%s”" % text if text else "Preparing a voice clip"

    def __init__(self, tts, presence, floor, player, turns, convert=to_board_wav):
        self.tts = tts              # server.gemini_tts, or None if it wouldn't import
        self.presence = presence
        self.floor = floor
        self.player = player
        self.turns = turns
        self.convert = convert

    def available(self):
        """Needs the Gemini SDK and a key; without them the tool isn't offered at all."""
        return self.tts is not None

    def busy(self):
        """The board can only play one thing at a time, and this clip has to wait its turn
        behind the reply — so if anything else is already queued, say so now rather than
        generating a clip that would be played over."""
        return bool(self.floor.streaming or self.player.queue or self.turns.speech_pending)

    def run(self, inp):
        text = (inp.get("text") or "").strip()
        if not text:
            return "What should I say, and in which language?"
        if not self.presence.available:
            return NO_DEVICE
        if self.busy():
            return BUSY
        wav = scratch("speak")
        try:
            raw = self.tts.synthesize(text, voice=inp.get("voice"), style=inp.get("style"))
            self.convert(raw, wav)
        except Exception as e:
            discard(wav)              # a half-written clip would sit in the scratch dir
            return "Sorry, I couldn't generate that voice clip (%s)." % e
        self.turns.queue_speech(wav)      # played right after the reply, then discarded
        return "Ready — I'll say that on the speaker right after this."


__all__ = ["SpeakTextTool", "VOICES", "BUSY", "NO_VOICE"]
