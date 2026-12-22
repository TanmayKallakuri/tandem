"""A stand-in for the av package.

The real one carries GPL libraries (x264, x265) that tandem must not hand out. faster_whisper only
needs "import av" to work: tandem gives it sound as an array, never as a file to decode.
"""


def __getattr__(name: str) -> object:
    if name.startswith("__"):
        raise AttributeError(name)
    raise RuntimeError("tandem is installed without the audio file decoder (av), so it can't "
                       "read sound files. It only listens to the microphone.")
