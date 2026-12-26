"""/jarvis: a voice assistant for whoever is talking to the bot.

Say "Jarvis" and a request. The usual ways of putting a command are matched
directly, which is quickest. Anything else goes to OpenAI, as text, and it
answers or picks from the same commands. The speech work is done by a separate
process, see utils/jarvis/client.py.

The audio comes from the clip buffer's receiver, so while /record or /call has
the receiver the assistant hears nothing, and it picks up again afterwards.
"""
import asyncio
import datetime
import json
import logging
import os
import re
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks
from pydub import AudioSegment
from pydub.generators import Sine

from commands import music
from commands.clip import DEFAULT_CLIP_SECONDS, WINDOW_SECONDS
from utils import audio_player, clip_buffer, openai_chat
from utils.jarvis import client, intents
from utils.youtube_client import search
from utils.voice_client import MISSING_DEPENDENCY_MESSAGE, RECV_AVAILABLE

_log = logging.getLogger(__name__)
# One line per request, with timings and never with what was said.
_timing = logging.getLogger("jarvis.timing")

CHECK_INTERVAL = 5
# Where it's switched on, so that survives a restart: {guild id: channel id}
SETTINGS = client.ROOT / "data" / "jarvis.json"
IDENTIFIER = "jarvis"
MAX_SPOKEN = 350  # characters, about 25 seconds
MAX_WAIT = 12  # seconds a reply waits for the one before it to finish

ASK = ("You are the voice assistant in a Discord voice channel, and your reply will "
       "be read aloud. Answer in one or two short sentences of plain spoken English, "
       "with no markdown, lists, links or emoji. The request was transcribed from "
       "speech, so allow for misheard words. Search the web, once, when the answer "
       "depends on recent or live information such as weather, news or scores, and "
       "otherwise answer from what you know. Never read out links or sources. "
       "Everyone in the call hears your reply, so 'say hi to everyone' is answered "
       "with 'Hi everyone!' and 'flip a coin' with heads or tails, not control. If "
       "you need to know where they are, ask.\n\n"
       "If they tell you to control the music, volume, soundboard or a clip, or to "
       "post a message, call control once, listing every action the request needs in order, and write "
       "nothing: 'stop this and play some jazz' is stop_music and then play_song. "
       "For 'play' something, use play_sound if it's the name of a listed sound, "
       "allowing for how it may have been misheard, and play_song if they say it's "
       "a song, name an artist, or nothing listed sounds like it. "
       "Only do what was asked. A question about a song or an "
       "artist wants an answer, not a tool. Never claim to have done something "
       "without calling control, and if no action does it, say you can't.\n\n"
       "You hear whatever people say after your name, and often they are talking to "
       "each other, not to you. Always respond to questions, instructions, greetings "
       "and thanks. For anything else, such as a remark, a complaint, or the tail "
       "end of a sentence about you ('is broken again', 'last week', 'off', 'said "
       "something funny'), reply with only the word SKIP, and don't ask what they meant. SKIP is text for "
       "being ignored, and has nothing to do with skipping a song.")

# How alike a request and a sound's name must be to play the sound outright, and
# to leave it to the model whether they meant the sound or a song
SURE, MAYBE = 0.88, 0.65
MAX_SOUNDS = 400  # names the model is given
SOUNDS_FOR = 60  # seconds a server's list of sounds is kept

MAX_ACTIONS = 4  # carried out for one request
MAX_SOURCES = 3  # links posted with an answer from the web
MAX_MESSAGE = 1500  # characters


def _integer(description: str) -> dict:
    return {"type": "integer", "description": description}


# What the model can do: a description, parameters, and the Intent it stands for,
# the same one as saying the command outright.
ACTIONS = {
    "play_song": (
        "Find a song on YouTube and play it, or queue it if one is already playing. "
        "For a mood or genre, choose one well-known song that fits.",
        {"song": {"type": "string", "description": "Title and artist"}},
        lambda song: intents.Intent("play", song, youtube=True)),
    "skip_song": ("Skip the song that's playing.", {}, lambda: intents.Intent("skip")),
    "pause_music": ("Pause the music, to carry on later.", {},
                    lambda: intents.Intent("pause")),
    "resume_music": ("Carry on with paused music.", {}, lambda: intents.Intent("resume")),
    "stop_music": ("Stop the music and empty the queue.", {},
                   lambda: intents.Intent("stop")),
    "set_volume": ("Set the volume to an exact level.", {"level": _integer("1 to 100")},
                   lambda level: intents.Intent("volume", number=level)),
    "change_volume": (
        "Make it louder or quieter than it is now.",
        {"by": _integer("Negative for quieter. 10 is a bit, 20 is usual, 40 is a lot.")},
        lambda by: intents.Intent("volume", number=by, relative=True)),
    "play_sound": (
        "Play one of the sounds on the server's soundboard.",
        {"sound": {"type": "string", "description": "Its name, exactly as listed"}},
        lambda sound: intents.Intent("sound", sound)),
    "save_clip": (
        "Post a recording of what was just said in the voice channel.",
        {"seconds": {"type": ["integer", "null"], "description":
                     f"How far back, up to {WINDOW_SECONDS}. Null if they didn't say."}},
        lambda seconds: intents.Intent("clip", number=seconds)),
    "send_message": (
        "Post a text message in one of the server's channels. Only when they ask for "
        "something to be sent, posted or written there.",
        {"channel": {"type": ["string", "null"], "description":
                     "The channel's name. Null if they didn't say which."},
         "message": {"type": "string", "description":
                     "What to post: their words tidied up, or what they asked you to write"}},
        lambda channel, message: intents.Intent("message", message, channel=channel or "")),
}
# One tool that takes a list, not a tool each: given those, the model tends to
# call one and forget the rest of "skip this and turn it down".
CONTROL = openai_chat.tool(
    "control", "Control the music, volume, soundboard or clips, or post a message. "
               "Only for what one of the actions does.",
    actions={"type": "array", "description": "Everything they asked for, in order",
             "items": {"anyOf": [
                 openai_chat.record(description, action={"type": "string", "enum": [name]},
                                    **parameters)
                 for name, (description, parameters, _) in ACTIONS.items()]}})


def speakable(text: str) -> str:
    """An LLM's reply with anything that sounds wrong read aloud taken out."""
    text = re.sub(r"<think>.*?</think>", " ", text, flags=re.S)
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"^\s*(?:[-*#>]+|\d+\.)\s+", "", text, flags=re.M)
    text = re.sub(r"[*_`#~|]|[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]", "", text)
    text = " ".join(text.split())
    text = re.sub(r" ([.,!?])", r"\1", text)  # left by a citation taken out
    if len(text) <= MAX_SPOKEN:
        return text
    cut = text[:MAX_SPOKEN]
    end = max(cut.rfind(mark) for mark in ".!?")
    return cut[:end + 1] if end > 0 else cut.rsplit(" ", 1)[0]


def _notes(*pitches: int) -> AudioSegment:
    sound = AudioSegment.empty()
    for pitch in pitches:
        sound += Sine(pitch, sample_rate=48000).to_audio_segment(90).fade_in(8).fade_out(50)
    return sound


# Rising: heard the name, go on. Falling: not doing anything about it.
LISTENING, IGNORING = _notes(660, 990), _notes(520, 390)
CHIME_HEADROOM = 18.0  # dB, so it's well under the music


def load_settings() -> dict[int, int]:
    try:
        return {int(guild): int(channel)
                for guild, channel in json.loads(SETTINGS.read_text()).items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        _log.error("Couldn't read %s: %s", SETTINGS, exc)
        return {}


def save_settings(channels: dict) -> None:
    try:
        SETTINGS.parent.mkdir(exist_ok=True)
        written = SETTINGS.with_suffix(".tmp")
        written.write_text(json.dumps(
            {str(guild): channel.id for guild, channel in channels.items()}))
        os.replace(written, SETTINGS)
    except OSError as exc:
        _log.error("Couldn't save %s: %s", SETTINGS, exc)


class _Response:
    def is_done(self) -> bool:
        return True

    async def defer(self, **_) -> None:
        pass


class _Followup:
    def __init__(self, spoken: "SpokenInteraction"):
        self.spoken = spoken

    async def send(self, content=None, *, wait=False, ephemeral=False, **kwargs):
        self.spoken.sent_file = self.spoken.sent_file or "file" in kwargs
        return await self.spoken.channel.send(content, **kwargs)


class SpokenInteraction:
    """Stands in for a discord.Interaction, so a spoken request can use the same
    code as the slash command. Replies go to the channel /jarvis was run in."""

    def __init__(self, member: discord.Member, channel):
        self.user = member
        self.guild = member.guild
        self.channel = channel
        self.response = _Response()
        self.followup = _Followup(self)
        self.sent_file = False
        self.acted = False  # the LLM carried something out
        self.last_song = None  # url of the last one this request asked for
        # MusicCommands.announce posts to the channel for an old interaction
        self.created_at = discord.utils.utcnow() - datetime.timedelta(hours=1)


class Jarvis(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.worker = client.SpeechWorker(self.heard, self.report, self.woken)
        self.sounds: dict[int, tuple] = {}  # when fetched and what, by guild id
        self.turns: dict[int, asyncio.Lock] = {}  # one reply at a time, by guild id
        self.channels: dict[int, discord.abc.Messageable] = {}  # on, by guild id
        self.listening: dict[int, int] = {}  # guild id -> voice channel announced in
        self.tasks: set[asyncio.Task] = set()
        self.check.start()

    async def cog_unload(self):
        self.check.cancel()
        for guild_id in list(self.channels):
            guild = self.bot.get_guild(guild_id)
            if guild is not None:
                self._stop_listening(guild)
        self.channels.clear()
        self.worker.stop()

    # --- listening -------------------------------------------------------

    @tasks.loop(seconds=CHECK_INTERVAL)
    async def check(self):
        """Listen wherever it's switched on and the bot is in a channel.

        Polling, like the clip cog: it also covers the receiver coming free
        after a recording or a call.
        """
        for guild_id in list(self.channels):
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            try:
                await self._listen(guild)
            except Exception:
                _log.exception("Couldn't start listening in %s", guild_id)

    @check.before_loop
    async def before_check(self):
        await self.bot.wait_until_ready()
        for guild_id, channel_id in load_settings().items():
            self.channels.setdefault(guild_id, self.bot.get_channel(channel_id) or
                                     self.bot.get_partial_messageable(
                                         channel_id, guild_id=guild_id))

    async def _listen(self, guild: discord.Guild) -> bool:
        """Start listening in `guild` if possible. True if it's listening."""
        voice_client = guild.voice_client
        if voice_client is None or not voice_client.is_connected():
            self._stop_listening(guild)
            return False
        channel = voice_client.channel
        if self.listening.get(guild.id) != channel.id:
            self._stop_listening(guild)
            if not self.worker.wanted:
                self.worker.start()  # not before it's needed: it's 400MB
            if not self.worker.ready:
                return False  # still loading
            # Told before heard: nothing is passed on until the notice is up.
            if not await self._announce(guild, channel):
                return False
            if guild.id not in self.channels or guild.voice_client is not voice_client \
                    or voice_client.channel != channel:
                return False  # changed while the notice was being sent
            self.listening[guild.id] = channel.id
            clip_buffer.set_listener(guild, self._listener(guild.id))
        clip_buffer.start(voice_client)  # no-op if it's running or busy
        return True

    def _listener(self, guild_id: int):
        def listener(user, pcm: bytes) -> None:
            if not user.bot:
                self.worker.feed(guild_id, user.id, pcm)
        return listener

    async def _announce(self, guild: discord.Guild, channel) -> bool:
        notice = (f"🎙️  I'm listening for **\"Jarvis\"** in {channel.mention}. "
                  f"Only what follows it is transcribed, and I don't save audio or "
                  f"text. Simple commands are handled here; anything else goes to OpenAI "
                  f"as text, with the names of the song that's playing and your soundboard's "
                  f"sounds, and it may search "
                  f"the web. `/jarvis enabled:false` turns this off.")
        for target in (channel, self.channels[guild.id]):
            try:
                await target.send(notice)
                return True
            except discord.HTTPException:
                continue
        _log.warning("Not listening in %s: nowhere to post the notice", guild.id)
        return False

    def _stop_listening(self, guild: discord.Guild) -> None:
        if self.listening.pop(guild.id, None) is not None:
            clip_buffer.set_listener(guild, None)
            self.worker.forget(guild.id)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before, after):
        if member.id != self.bot.user.id or before.channel == after.channel:
            return
        self._stop_listening(member.guild)
        if member.guild.id in self.channels and after.channel is not None:
            await self._listen(member.guild)

    @app_commands.command(name="jarvis",
                          description="Turn the \"Jarvis\" voice assistant on or off")
    @app_commands.describe(enabled="Leave blank to see the current setting")
    async def jarvis(self, inter: discord.Interaction, enabled: bool = None):
        await inter.response.defer()
        guild = inter.guild
        if guild is None:
            return await inter.followup.send("This only works in a server.")

        if enabled is None:
            if guild.id not in self.channels:
                state = "**off** here"
            elif guild.id not in self.listening:
                state = "**on** here, but not listening right now"
            elif not clip_buffer.is_receiving(guild):
                state = "**on** here, paused during a recording or call"
            else:
                state = "**on** here and listening"
            return await inter.followup.send(f"Jarvis is {state}.")

        if not enabled:
            self.channels.pop(guild.id, None)
            save_settings(self.channels)
            self._stop_listening(guild)
            if not self.channels:
                self.worker.stop()  # gives back its memory
            return await inter.followup.send("Jarvis **off**. I've stopped listening.")

        if not RECV_AVAILABLE:
            return await inter.followup.send(MISSING_DEPENDENCY_MESSAGE)
        needed = await asyncio.to_thread(client.missing)
        if needed:
            return await inter.followup.send(f"Jarvis isn't set up yet. Run {needed} first.")

        self.channels[guild.id] = inter.channel
        save_settings(self.channels)
        self.worker.start()
        where = ("I'll post in the voice channel's chat when I start listening."
                 if guild.voice_client is not None else
                 "I'll start listening once I'm in a voice channel: use `/join`.")
        await inter.followup.send(
            f"Jarvis **on**, and I'll remember that. {where}\nSay \"Jarvis\", then: play a song, skip, pause, "
            f"resume, stop, volume 40, play the airhorn sound, clip that, or a question. "
            f"You can combine them: \"skip this and turn it down a bit\".")

    # --- requests --------------------------------------------------------

    def heard(self, guild_id: int, user_id: int, details: dict) -> None:
        """A request came back from the worker. On the event loop."""
        task = asyncio.create_task(self._answer(guild_id, user_id, details))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def woken(self, guild_id: int, user_id: int, heard: bool) -> None:
        """Someone said the name (`heard`), or said it and then nothing else."""
        if guild_id in self.listening:
            self._chime(self.bot.get_guild(guild_id), LISTENING if heard else IGNORING)

    def _chime(self, guild, sound: AudioSegment) -> None:
        self._in_background(audio_player.play_in(guild, sound, f"{IDENTIFIER}-chime",
                                                 CHIME_HEADROOM), "A chime")

    def report(self, stats: dict) -> None:
        """Counts only, to tell a missed wake word from one that never came."""
        _timing.info(
            "last minute: up to %d talking, %d wake words (%d with nothing after, %d cut short), "
            "%d near misses, up to %.1fs behind, %.1fs of audio dropped",
            stats.get("talking", 0), stats.get("wakes", 0), stats.get("silent", 0),
            stats.get("scraps", 0),
            stats.get("near", 0), stats.get("behind", 0),
            stats.get("skipped", 0) + stats["dropped"])

    async def _wait_for_silence(self, guild) -> None:
        """Let the reply that's playing finish. A new one would replace it."""
        player = audio_player.audioClients.get(guild)
        deadline = time.monotonic() + MAX_WAIT
        while player is not None and player.is_playing(IDENTIFIER) \
                and time.monotonic() < deadline:
            await asyncio.sleep(0.05)

    async def _answer(self, guild_id: int, user_id: int, details: dict) -> None:
        guild = self.bot.get_guild(guild_id)
        if guild is None or guild_id not in self.listening:
            return
        member = guild.get_member(user_id)
        voice_client = guild.voice_client
        if member is None or not member.voice or voice_client is None \
                or member.voice.channel != voice_client.channel:
            return
        intent = intents.parse(details["text"])
        if intent is None:
            return

        began = time.monotonic()
        spoken = SpokenInteraction(member, self.channels[guild_id])
        try:
            reply = await getattr(self, f"_do_{intent.kind}")(spoken, intent)
        except Exception as exc:
            # The type only: a message could quote what was said.
            _log.error("A %s request failed: %s", intent.kind, type(exc).__name__)
            reply = "Sorry, that didn't work."
        if not reply:
            # a sound is playing, or it wasn't meant for us
            _timing.info("%s: no spoken reply, %.1fs request", intent.kind, details["length"])
            if intent.kind == "ask" and not spoken.acted:
                self._chime(guild, IGNORING)
            return
        decided = time.monotonic()
        pcm = await self.worker.speak(reply)
        if not pcm or guild_id not in self.listening:
            return
        sound = AudioSegment(pcm, metadata={"channels": 2, "sample_width": 2,
                                            "frame_rate": 48000, "frame_width": 4})
        voiced = time.monotonic()
        async with self.turns.setdefault(guild_id, asyncio.Lock()):
            await self._wait_for_silence(guild)
            waited = time.monotonic() - voiced
            await audio_player.play_in(guild, sound, IDENTIFIER)
        done = time.monotonic()
        _timing.info(
            "%s: %.2fs from end of speech to reply (pause and queue %.2f, "
            "transcribe %.2f, act %.2f, voice %.2f, wait for another reply %.2f), "
            "%.1fs request", intent.kind,
            done - details["ended"], began - details["ended"] - details["transcribe"],
            details["transcribe"], decided - began, voiced - decided,
            waited, details["length"])

    def _music(self):
        return self.bot.get_cog("MusicCommands")

    def _playing(self, guild) -> str:
        """What the model is told about the music."""
        song = music.now_playing.get(guild.id)
        if song is None:
            return "No music is playing."
        paused = audio_player.audioClients.get(guild)
        paused = paused is not None and paused.is_paused(f"{guild.id}-music")
        return (f"{'Paused' if paused else 'Now playing'}: {song.yt.title}, "
                f"uploaded by {song.yt.author}.")

    async def _queued(self, guild_id: int, url: str) -> None:
        """Wait for a song that was just asked for to take its place in line."""
        deadline = time.monotonic() + MAX_WAIT
        while time.monotonic() < deadline:
            current = music.now_playing.get(guild_id)
            if any(song.url == url for song in
                   [*music.music_queue.get(guild_id, []), *([current] if current else [])]):
                return
            await asyncio.sleep(0.1)

    def _in_background(self, coroutine, what: str) -> None:
        async def run():
            try:
                await coroutine
            except Exception as exc:
                _log.error("%s failed: %s", what, type(exc).__name__)
        task = asyncio.create_task(run())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _sounds(self, guild) -> dict:
        """The server's soundboard, as {name: id}."""
        fetched, sounds = self.sounds.get(guild.id, (None, {}))
        if fetched is None or time.monotonic() - fetched > SOUNDS_FOR:
            board = self.bot.get_cog("SoundboardCommands")
            try:
                sounds = await asyncio.to_thread(lambda: {
                    row["name"]: row["_id"] for row in
                    board.soundboardCollection.find({"server": guild.id}, {"name": 1})})
            except Exception as exc:  # songs and questions should still work
                _log.error("Couldn't list the soundboard: %s", type(exc).__name__)
                return sounds
            self.sounds[guild.id] = time.monotonic(), sounds
        return sounds

    async def _do_play(self, spoken, intent) -> str:
        if not intent.youtube:
            names = list(await self._sounds(spoken.guild))
            if intents.closest(intent.text, names, SURE):
                return await self._do_sound(spoken, intent)
            if intents.closest(intent.text, names, MAYBE):
                return await self._do_ask(spoken, intents.Intent(
                    "ask", f"play {intent.text}", song=intent.text))
        return await self._play_song(spoken, intent.text)

    async def _play_song(self, spoken, query: str) -> str:
        player = self._music()
        results = await asyncio.to_thread(search, query)
        if not results:
            return "I couldn't find that song."
        # /play's coroutine lasts as long as the music does. It posts what it's
        # playing, or why it can't, in the channel.
        url, before = results[0]["url"], spoken.last_song
        spoken.last_song = url

        async def play():
            if before is not None:  # "play this and then that", in that order
                await self._queued(spoken.guild.id, before)
            await player.play.callback(player, spoken, url)
        self._in_background(play(), "Playing a song")
        title = re.sub(r"[(\[].*?[)\]]", "", results[0]["title"]).split("|")[0]
        return f"Getting {speakable(title)[:80]}."

    async def _do_sound(self, spoken, intent) -> str:
        board = self.bot.get_cog("SoundboardCommands")

        sounds = await self._sounds(spoken.guild)
        sound = sounds.get(intents.closest(intent.text, list(sounds)))
        if sound is not None:
            await board.playUrl(spoken, sound)
            return ""
        if intent.song:
            return await self._play_song(spoken, intent.song)
        if sounds and not spoken.acted:  # it may see what was misheard
            return await self._do_ask(spoken, intents.Intent(
                "ask", f"play the {intent.text} sound from the soundboard"))
        return f"I don't have a sound called {intent.text}."

    async def _do_skip(self, spoken, intent) -> str:
        identifier = self._music().generate_music_identitiy(spoken)
        if not audio_player.is_playing(spoken, identifier):
            return "Nothing is playing."
        audio_player.stop_user(spoken, identifier)
        return "Skipped."

    async def _do_pause(self, spoken, intent) -> str:
        identifier = self._music().generate_music_identitiy(spoken)
        if not audio_player.is_playing(spoken, identifier):
            return "Nothing is playing."
        audio_player.pause_user(spoken, identifier)
        return "Paused."

    async def _do_resume(self, spoken, intent) -> str:
        identifier = self._music().generate_music_identitiy(spoken)
        if not audio_player.is_paused(spoken, identifier):
            if intent.text == "pause":
                return await self._do_pause(spoken, intent)
            if audio_player.is_playing(spoken, identifier):
                return "It's already playing."
            if intent.text:  # "play the music", with none to carry on with
                return await self._do_ask(spoken, intents.Intent("ask", intent.text))
            return "Nothing is paused."
        audio_player.resume_user(spoken, identifier)
        return "Resuming."

    async def _do_stop(self, spoken, intent) -> str:
        self._music().stop_music(spoken)
        return "Stopped."

    async def _do_volume(self, spoken, intent) -> str:
        level = intent.number
        if intent.relative:
            current = audio_player.audioVolume.get(spoken.guild, audio_player.DEFAULT_VOLUME)
            level = max(1, min(100, current + level))
        elif not 1 <= level <= 100:
            return "Volume goes from one to a hundred."
        audio_player.set_volume(spoken, level)
        return f"Volume {level}."

    async def _do_clip(self, spoken, intent) -> str:
        clips = self.bot.get_cog("Clips")
        seconds = max(1, min(WINDOW_SECONDS, intent.number or DEFAULT_CLIP_SECONDS))
        await clips.clip.callback(clips, spoken, seconds)
        return "Clipped." if spoken.sent_file else "I couldn't clip that."

    async def _do_message(self, spoken, intent) -> str:
        """Only where the person asking could post it themselves, under their
        name and without pinging anyone: everyone in the call can use this."""
        def allowed(channel) -> bool:
            return all(rights.view_channel and rights.send_messages for rights in
                       (channel.permissions_for(spoken.user),
                        channel.permissions_for(spoken.guild.me)))

        channels = {channel.name: channel for channel in
                    [*spoken.guild.voice_channels, *spoken.guild.text_channels]
                    if allowed(channel)}
        if intent.channel:
            channel = channels.get(intents.closest(intent.channel, list(channels)))
            if channel is None:
                return f"I can't find a channel called {intent.channel} that you can post in."
        else:
            channel = next((one for one in channels.values()
                            if one.id == spoken.channel.id), None)
            if channel is None:
                return "Which channel should I post that in?"
        name = discord.utils.escape_markdown(spoken.user.display_name)
        await channel.send(f"💬  **{name}** (via Jarvis): {intent.text[:MAX_MESSAGE]}",
                           allowed_mentions=discord.AllowedMentions.none())
        return f"Sent to {speakable(re.sub(r'[-_]', ' ', channel.name))}."

    async def _do_ask(self, spoken, intent) -> str:
        sounds = list(await self._sounds(spoken.guild))[:MAX_SOUNDS]
        try:
            answer, calls, sources = await asyncio.to_thread(
                openai_chat.ask,
                f"{ASK}\n\nIt is {datetime.datetime.now():%A %d %B %Y, %H:%M}. "
                f"{self._playing(spoken.guild)}\n\nSounds on the soundboard: "
                f"{json.dumps(sounds, ensure_ascii=False)}", intent.text,
                [CONTROL, openai_chat.WEB_SEARCH])
        except openai_chat.OpenAIError as exc:
            if intent.song:
                return await self._play_song(spoken, intent.song)
            return str(exc)
        if calls:
            actions = [action for _, arguments in calls for action in arguments["actions"]]
            if not actions:
                return "Sorry, I can't do that."
            spoken.acted = True
            replies = []
            for action in actions[:MAX_ACTIONS]:
                wanted = ACTIONS[action.pop("action")][2](**action)
                _timing.info("ask: chose %s", wanted.kind)
                replies.append(await getattr(self, f"_do_{wanted.kind}")(spoken, wanted))
            return " ".join(filter(None, replies))
        if answer.strip(" .\"").upper() == "SKIP":
            return ""  # people talking about Jarvis, not to it
        if sources:
            links = " · ".join(f"[{re.sub(r'[][]', '', title)[:80]}](<{url}>)"
                               for title, url in sources[:MAX_SOURCES])
            try:
                await spoken.channel.send(f"🔎  {links}")
            except discord.HTTPException:
                _log.warning("Couldn't post an answer's sources")
        return speakable(answer) or "Sorry, I didn't get an answer."


async def setup(bot):
    print("Adding Jarvis")
    if not _timing.handlers:
        # straight to stderr, like the command log in bot.py
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("[JARVIS] %(message)s"))
        _timing.addHandler(handler)
        _timing.setLevel(logging.INFO)
        _timing.propagate = False
    await bot.add_cog(Jarvis(bot))


async def teardown(bot):
    print("Unloaded Jarvis")
