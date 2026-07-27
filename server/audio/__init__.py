"""Audio: temp-file scratch space, format conversion, DSP, speech-to-text and text-to-speech.

Everything here is about *producing or measuring* audio. Nothing in this package talks
to the board or the event bus — playback lives with the device client, so these modules
stay importable (and testable) on their own.

``convert.to_board_wav`` is the single door into the board's 16 kHz mono format; every
source (both TTS providers, music, uploads, recordings) goes through it.
"""
