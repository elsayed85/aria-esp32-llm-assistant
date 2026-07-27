"""Audio: temp-file scratch space, DSP, speech-to-text and text-to-speech.

Everything here is about *producing or measuring* audio. Nothing in this package talks
to the board or the event bus — playback lives with the device client, so these modules
stay importable (and testable) on their own.
"""
