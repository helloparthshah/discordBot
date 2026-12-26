"""Working out which requests are commands, without asking the LLM.

Patterns match the whole request, so "stop the music" is a command but "how do I
stop hiccups" is a question.
"""
import difflib
import re
from dataclasses import dataclass

VOLUME_STEP = 20


@dataclass(frozen=True)
class Intent:
    kind: str                 # play, skip, pause, resume, stop, volume, sound, clip, ask,
                              # message (only ever chosen by the LLM)
    text: str = ""            # what to play, or the question, or for resume, what to do
                              # instead if nothing is paused
    number: int | None = None  # volume level or change, or seconds to clip
    relative: bool = False    # volume: `number` is a change rather than a level
    youtube: bool = False     # play: they said it's a song, so not a sound
    channel: str = ""         # message: where, or empty for the usual one
    song: str = ""            # what to search for if there's no such sound, or no LLM


_UNITS = {word: n for n, word in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen "
    "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {word: n * 10 for n, word in enumerate(
    "twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}

_NUMBER = r"(?P<n>\d+|[a-z]+(?:[ -][a-z]+)??)"
_MUSIC = r"(?:it|this|that|(?:the |this |that )?(?:music|song|track|audio|playback))"
_LEAD = re.compile(
    r"^(?:(?:hey|hay|ok|okay)[ ,]+)?(?:jarvis\b[ ,.!?]*)?"
    r"(?:(?:please|can you|could you|would you|will you|go ahead and)[ ,]+)*", re.I)
_TAIL = re.compile(r"(?:[ ,]+(?:please|for me|jarvis|thanks|thank you|now))+$", re.I)

_SKIP = re.compile(r"(?:skip|next)(?: (?:this|that|it|the|to the next))?(?: (?:song|track|one|on))?"
                   r"|(?:play|go to|skip to) the next (?:song|track|one)")
_PAUSE = re.compile(rf"pause(?: {_MUSIC})?")
_RESUME = re.compile(rf"(?:resume|unpause|continue|keep playing)(?: playing)?(?: {_MUSIC})?"
                     r"|play|keep (?:going|it going)|go on|carry on"
                     r"|start (?:it|the (?:music|song))(?: (?:again|back up))?")
# Resume if something is paused. If not, the model works out what they meant.
_PLAY_IT = re.compile(rf"play (?:{_MUSIC}|again)(?: again)?")
_UNPAUSE = re.compile(rf"un pause(?: {_MUSIC})?")
# How "unpause" is often heard, but also how "pause" can be
_MAYBE_UNPAUSE = re.compile(rf"(?:and|on|sun) pause(?: {_MUSIC})?")
_RESUME_HEARD_AS = ("zoom", "rezoom", "resin")
_STOP = re.compile(rf"stop(?: playing)?(?: (?:{_MUSIC}|everything))?")
_LEVEL = re.compile(
    rf"(?:(?:set|change|turn|put) )?(?:the |your )?(?:music )?volume(?: (?:up|down))?"
    rf"(?: (?:to|at))? {_NUMBER}(?: ?%| percent)?"
    rf"|turn {_MUSIC} (?:up |down )?to {_NUMBER.replace('?P<n>', '?P<m>')}(?: ?%| percent)?")
_THING = rf"(?:{_MUSIC}|(?:the |your )?volume)"
_UP = re.compile(rf"turn (?:up {_THING}|{_THING} up)|(?:make it )?louder|volume up"
                 r"|(?:raise|increase) the volume")
_DOWN = re.compile(rf"turn (?:down {_THING}|{_THING} down)|(?:make it )?(?:quieter|softer)"
                   r"|volume down|(?:lower|decrease|reduce) the volume")
# "Clip that" is often heard as one of these
_CLIP = re.compile(rf"(?:click|flip|put|hit) that|clip(?: (?:that|this|it))?(?: the)?(?: last {_NUMBER} seconds?)?")
_SOUND_LAST = re.compile(r"play (?:the |a |an )?(?P<x>.+?) sound(?: effect)?"
                         r"(?: (?:from|on) the sound ?board)?", re.I)
_SOUND_FIRST = re.compile(r"play (?:the |a )?(?:sound ?board )?sound(?: effect)?"
                          r"(?: called| named)? (?P<x>.+)", re.I)
_BOARD = re.compile(r"play (?:the |a |an )?(?P<x>.+?) (?:from|on) the sound ?board", re.I)
_PLAY = re.compile(r"play (?:me )?(?P<song>the song )?(?P<x>.+?)"
                   r"(?P<youtube> (?:on|from|off) you ?tube)?", re.I)


# Not a title to search for: "play something chill", "play Espresso and then Taste"
_VAGUE = re.compile(r"(?:some|something|anything)\b|.+\b(?:and then|then play|and play"
                    r"|and (?:turn|set|make|skip))\b", re.I)

_FIRST_WORDS = ("skip", "next", "pause", "resume", "stop", "clip", "turn", "volume")


def number(words: str) -> int | None:
    """'40', 'forty' or 'forty five' as an int."""
    if words.isdigit():
        return int(words)
    if words in ("max", "maximum", "full", "a hundred", "one hundred", "hundred"):
        return 100
    if words == "half":
        return 50
    total = 0
    parts = re.split(r"[ -]", words)
    for position, part in enumerate(parts):
        if part in _TENS and position == 0:
            total += _TENS[part]
        elif part in _UNITS and (position == 0 or (total and 0 < _UNITS[part] < 10)):
            total += _UNITS[part]
        else:
            return None
    return total


def parse(heard: str) -> Intent | None:
    """None if there's nothing in it but the wake word."""
    intent = _parse(heard)
    if intent is None or intent.kind != "ask":
        return intent
    # The end of "Jarvis" can run into the first word: "splay", "presume" for
    # "resume". Correct it if that makes the whole thing a command.
    words = intent.text.split()
    before = ""
    while len(words) > 1 and (word := re.sub(r"\W", "", words[0].lower())) in (
            "s", "is", "to", "this", "lets"):
        before, words = word, words[1:]
    first = re.sub(r"\W", "", words[0].lower())
    if before and first == "play":
        rest = _parse(" ".join(words))
        # "this play is great" isn't asking for anything
        if rest.kind == "resume" or before in ("s", "lets"):
            return rest
    if first in _RESUME_HEARD_AS:
        corrected = _parse(" ".join(["resume", *words[1:]]))
        if corrected.kind == "resume":
            return corrected
    if first in ("splay", "display"):
        return _parse(" ".join(["play", *words[1:]]))
    for command in difflib.get_close_matches(first, _FIRST_WORDS, n=2, cutoff=0.6):
        corrected = _parse(" ".join([command, *words[1:]]))
        if corrected.kind not in ("ask", "play", "sound"):
            return corrected
    return intent


def only_the_name(heard: str) -> bool:
    """Whether this is just "Jarvis" or the hiss at the end of it ("Psss").

    Whisper also writes "you" when there's next to nothing to hear.
    """
    rest = re.sub(r"[^a-z0-9]", "", _LEAD.sub("", " ".join(heard.split())).lower())
    return not re.search(r"[aeiouy0-9]", rest) or rest == "you"


def is_command(heard: str) -> bool:
    """Whether this can be carried out without asking the LLM."""
    intent = None if only_the_name(heard) else parse(heard)
    return intent is not None and intent.kind != "ask"


def _parse(heard: str) -> Intent | None:
    whole = _LEAD.sub("", " ".join(heard.split())).strip(" .,!?")
    if not whole:
        return None
    # A song keeps its ending: "play Please Please Please" is not "play"
    play = _PLAY.fullmatch(whole)
    text = _TAIL.sub("", whole)
    named = bool(play and (play["song"] or play["youtube"]))
    # Whisper can get stuck on a one-word request: "Stop Stop Stop Stop Stop"
    if re.fullmatch(r"(\w+)(?:\W+\1){3,}", text, re.I):
        text = text.split()[0]
    elif stuck := re.fullmatch(r"(\w+(?:\W+\w+){1,2}?)(?:\W+\1){2,}", text, re.I):
        text = stuck[1]  # "clip that clip that clip that"
    if play and text.lower() == "play" and play["x"].lower() != "please":
        return Intent("play", play["x"], youtube=named)
    plain = re.sub(r"[,.!?]", "", text.lower()).replace("un-pause", "un pause")

    if _SKIP.fullmatch(plain):
        return Intent("skip")
    if _PAUSE.fullmatch(plain):
        return Intent("pause")
    if _RESUME.fullmatch(plain) or _UNPAUSE.fullmatch(plain):
        return Intent("resume")
    if _MAYBE_UNPAUSE.fullmatch(plain):
        return Intent("resume", "pause")
    if _PLAY_IT.fullmatch(plain) and not named:
        return Intent("resume", text)
    if _STOP.fullmatch(plain):
        return Intent("stop")

    if _UP.fullmatch(plain):
        return Intent("volume", number=VOLUME_STEP, relative=True)
    if _DOWN.fullmatch(plain):
        return Intent("volume", number=-VOLUME_STEP, relative=True)
    if match := _LEVEL.fullmatch(plain):
        level = number(match["n"] or match["m"])
        if level is not None:
            return Intent("volume", number=level)

    if match := _CLIP.fullmatch(plain):
        return Intent("clip", number=number(match["n"]) if match["n"] else None)

    for pattern in (_BOARD, _SOUND_LAST, _SOUND_FIRST):
        if match := pattern.fullmatch(text):
            # "play the sound of silence" looks like a sound but is a song
            song = play["x"] if pattern is _SOUND_FIRST else ""
            return Intent("sound", match["x"], song=song)
    if play and _VAGUE.match(play["x"]):
        return Intent("ask", text, song=play["x"])
    if play:
        return Intent("play", play["x"], youtube=named)
    return Intent("ask", text)


def closest(wanted: str, names: list[str], cutoff: float = 0.7) -> str | None:
    """The name that sounds most like what was heard: 'air horn' for 'Airhorn'."""
    def squash(name: str) -> str:
        return re.sub(r"[\W_]", "", name.lower())

    for name in names:  # "rizz" and "rizz++" only differ in what's squashed
        if name.lower() == wanted.lower():
            return name
    by_squashed = {squash(name): name for name in reversed(names) if squash(name)}
    found = difflib.get_close_matches(squash(wanted), by_squashed, n=1, cutoff=cutoff)
    return by_squashed[found[0]] if found else None
