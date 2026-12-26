"""python -m unittest tests.test_jarvis

Covers the parts of /jarvis that need no models, network or Discord.
"""
import tempfile
import types
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from commands import jarvis
from commands.jarvis import ACTIONS, MAX_SPOKEN, speakable
from utils import clip_buffer
from utils.openai_chat import Answer, _read
from utils.jarvis.intents import Intent, closest, only_the_name, parse
from utils.voice_client import voice_recv


class Settings(unittest.TestCase):
    def test_remembered(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(jarvis, "SETTINGS", Path(folder) / "data" / "jarvis.json"):
            self.assertEqual(jarvis.load_settings(), {})
            jarvis.save_settings({1: MagicMock(id=22)})
            self.assertEqual(jarvis.load_settings(), {1: 22})
            jarvis.save_settings({})
            self.assertEqual(jarvis.load_settings(), {})
            for broken in ("", "[]", '{"a": 1}', '{"1": null}'):
                jarvis.SETTINGS.write_text(broken)
                with self.assertLogs(jarvis._log):
                    self.assertEqual(jarvis.load_settings(), {})


class Tools(unittest.IsolatedAsyncioTestCase):
    def test_every_action_is_a_command(self):
        for name, (_, parameters, to_intent) in ACTIONS.items():
            intent = to_intent(**dict.fromkeys(parameters, 1))
            self.assertTrue(hasattr(jarvis.Jarvis, f"_do_{intent.kind}"), name)

    async def test_actions_run_in_order(self):
        cog, done = MagicMock(), []
        spoken = MagicMock()

        async def record(spoken, intent):
            done.append((intent.kind, intent.number))
            return f"{intent.kind}."
        cog._do_skip = cog._do_volume = record
        cog._sounds = AsyncMock(return_value={})
        calls = [("control", {"actions": [
            {"action": "skip_song"}, {"action": "change_volume", "by": -10}]})]
        with patch.object(jarvis.openai_chat, "ask", return_value=Answer("", calls, [])):
            reply = await jarvis.Jarvis._do_ask(cog, spoken, parse("skip it and turn it down a bit"))
        self.assertEqual(done, [("skip", None), ("volume", -10)])
        self.assertEqual(reply, "skip. volume.")


    async def test_resume(self):
        """("play the music", paused, playing) -> what happens"""
        for heard, paused, playing, expected in (
                ("resume", True, True, "Resuming."), ("resume", False, False, "Nothing is paused."),
                ("play the music", True, True, "Resuming."), ("play it", False, True, "It's already playing."),
                ("play some music", False, False, "asked"), ("play the music", False, False, "asked"),
                ("and pause", True, True, "Resuming."), ("and pause", False, True, "paused")):
            cog = MagicMock(_do_ask=AsyncMock(return_value="asked"),
                            _do_pause=AsyncMock(return_value="paused"))
            with patch.object(jarvis, "audio_player") as player:
                player.is_paused.return_value, player.is_playing.return_value = paused, playing
                intent = parse(heard)
                reply = await getattr(jarvis.Jarvis, f"_do_{intent.kind}")(cog, MagicMock(), intent) \
                    if intent.kind == "resume" else "asked"
                self.assertEqual(reply, expected, heard)
                self.assertEqual(player.resume_user.called, expected == "Resuming.")

    async def test_sound_or_song(self):
        cog = MagicMock(_sounds=AsyncMock(return_value={"Baby": 1, "tau tau": 2, "N": 3}))
        for name in ("_do_sound", "_do_ask", "_play_song"):
            setattr(cog, name, AsyncMock(return_value=name))
        for said, expected in (
                ("play baby", "_do_sound"), ("Play Tau-Tau.", "_do_sound"),
                ("play the song baby", "_play_song"), ("play baby on YouTube", "_play_song"),
                ("play Baby by Justin Bieber", "_play_song"), ("play tau tow", "_do_ask"),
                ("play Espresso", "_play_song"), ("play In the End", "_play_song")):
            with self.subTest(said):
                self.assertEqual(await jarvis.Jarvis._do_play(cog, MagicMock(), parse(said)), expected)
        self.assertIn("baby", [call.args[1] for call in cog._play_song.await_args_list])

    async def test_messages_go_only_where_the_speaker_can_post(self):
        def channel(name, id, *cannot_post):
            made = MagicMock(id=id, send=AsyncMock())
            made.name = name
            made.permissions_for = lambda who: MagicMock(
                view_channel=True, send_messages=who not in cannot_post)
            return made
        speaker = MagicMock(display_name="Al*ex")
        guild = MagicMock(voice_channels=[])
        general, staff = channel("\U0001f4ac-general", 1), channel("staff", 2, speaker)
        muted = channel("news", 3, guild.me)
        guild.text_channels = [general, staff, muted]
        spoken = MagicMock(user=speaker, guild=guild, channel=general)

        async def send(where):
            return await jarvis.Jarvis._do_message(
                None, spoken, Intent("message", "hi @everyone", channel=where))
        self.assertEqual(await send("General"), "Sent to general.")
        await send("")
        self.assertEqual(general.send.await_count, 2)
        self.assertIn("Al\\*ex", general.send.await_args.args[0])
        self.assertFalse(general.send.await_args.kwargs["allowed_mentions"].everyone)
        for where in ("staff", "news", "nowhere"):
            self.assertIn("can't find", await send(where))
        staff.send.assert_not_awaited()
        spoken.channel = staff
        self.assertIn("Which channel", await send(""))

    def test_citations_are_taken_out(self):
        text = "They won ([a](http://a)). Again ([b](http://b))"
        notes = [{"type": "url_citation", "url": f"http://{name}", "title": name,
                  "start_index": text.index(f"([{name}"),
                  "end_index": text.index(f"([{name}") + 15} for name in "ab"]
        answer = _read([{"type": "message", "content": [
            {"type": "output_text", "text": text, "annotations": notes}]}])
        self.assertEqual(answer.text, "They won . Again ")
        self.assertEqual(answer.sources, [("a", "http://a"), ("b", "http://b")])


class Commands(unittest.TestCase):
    def check(self, kind, *phrases, **fields):
        for phrase in phrases:
            with self.subTest(phrase):
                intent = parse(phrase)
                self.assertEqual(intent and intent.kind, kind)
                for name, value in fields.items():
                    self.assertEqual(getattr(intent, name), value)

    def test_playback(self):
        self.check("skip", "Skip this song.", "Hey Jarvis, skip.", "Next song", "play the next one")
        self.check("pause", "Pause the music.", "pause it", "s. pause", "This pause")
        self.check("resume", "Resume.", "Play.", "play please", "continue playing", "unpause the song")
        self.check("stop", "Stop.", "stop the music please", "stop playing",
                   "Stop Stop Stop Stop Stop Stop")

    def test_volume(self):
        self.check("volume", "Set the volume to 40%.", "volume forty",
                   "volume to forty percent", "turn it down to 40", number=40, relative=False)
        self.check("volume", "set the volume to forty five percent", number=45)
        self.check("volume", "set the volume to one hundred", number=100)
        self.check("volume", "turn it up", "Louder.", "turn up the music", number=20, relative=True)
        self.check("volume", "Turn the music down.", "quieter", number=-20, relative=True)

    def test_songs(self):
        self.check("play", "Play Espresso by Sabrina Carpenter.",
                   "could you play Espresso by Sabrina Carpenter",
                   text="Espresso by Sabrina Carpenter")
        self.check("play", "play Please Please Please", text="Please Please Please")
        self.check("play", "play thank you", text="thank you")
        self.check("play", "play Sweet but Psycho", "play Stop and Stare")
        self.check("ask", "play something chill", "play some jazz",
                   "play Espresso and then Taste", "play Espresso and turn it up")

    def test_sounds(self):
        self.check("sound", "Play the airhorn sound.", "play the airhorn sound effect please",
                   "play airhorn from the soundboard", text="airhorn")
        self.check("sound", "play the sound of silence", song="the sound of silence")
        self.assertEqual(closest("air horn", ["bruh", "Airhorn"]), "Airhorn")
        self.assertIsNone(closest("of silence", ["bruh", "Airhorn"]))
        self.assertEqual(closest("Rizz", ["rizz", "rizz++"]), "rizz")
        self.assertEqual(closest("rizz", ["rizz++", "rizz"]), "rizz")

    def test_stuck_transcript(self):
        self.check("clip", "clip that clip that clip that clip that")
        self.assertEqual(parse("play Bye Bye Bye").text, "Bye Bye Bye")

    def test_clips(self):
        self.check("clip", "Clip that.", "clip it please", "click that", "Put that.")
        self.check("clip", "clip the last 20 seconds", number=20)

    def test_questions_are_not_commands(self):
        self.check("ask", "how do I stop hiccups?", "what's the volume of a sphere",
                   "who sings stop", "What is the capital of France?")

    def test_end_of_the_wake_word_in_front(self):
        self.check("play", "Splay blinding lights", text="blinding lights")
        self.check("resume", "Presume.", "to resume", "Zoom", "Zoom the music", "S. Play",
                   "Let's resume the music", "un-pause", "keep going")
        self.check("pause", "cause")
        self.check("skip", "Skit this song")
        self.check("ask", "is water wet", "top ten songs of all time", "because of what",
                   "cause of the war", "how do I resume a download")

    def test_loading_a_song_sounds_the_same(self):
        from pydub import effects
        from pydub.generators import Sine
        from utils.audio_player import normalize
        song = Sine(440).to_audio_segment(2500, volume=-9).set_channels(2).set_frame_rate(48000)
        self.assertEqual(normalize(song, 6.0).raw_data,
                         effects.normalize(song, headroom=6.0).raw_data)

    def test_only_the_name(self):
        for heard in ("", "Jarvis.", "Hey Jarvis!", "Psssss...", "Sss", "you"):
            self.assertTrue(only_the_name(heard), heard)
        for heard in ("Stop.", "Skip.", "Jarvis, play.", "40", "Who are you?"):
            self.assertFalse(only_the_name(heard), heard)

    def test_nothing_said(self):
        for phrase in ("", "Jarvis.", "Hey Jarvis!"):
            self.assertIsNone(parse(phrase))


class Spoken(unittest.TestCase):
    def test_markup_is_not_read_out(self):
        self.assertEqual(
            speakable("<think>hmm</think>**Paris** is [here](https://x.y).\n- One 🎉"),
            "Paris is here. One")

    def test_long_answers_end_on_a_sentence(self):
        short = speakable("A sentence of words. " * 50)
        self.assertLessEqual(len(short), MAX_SPOKEN)
        self.assertTrue(short.endswith("."))


@unittest.skipIf(voice_recv is None, "needs discord-ext-voice-recv")
class SharedReceiver(unittest.TestCase):
    def setUp(self):
        self.sink = None
        self.guild = MagicMock(id=1)
        client = self.client = MagicMock(spec=voice_recv.VoiceRecvClient, guild=self.guild)
        client.is_connected.return_value = True
        client.is_listening.side_effect = lambda: self.sink is not None
        client.listen.side_effect = lambda sink: setattr(self, "sink", sink)
        client.stop_listening.side_effect = lambda: setattr(self, "sink", None)
        self.guild.voice_client = client
        self.heard = []

    def tearDown(self):
        clip_buffer.set_listener(self.guild, None)
        clip_buffer.set_enabled(self.guild, True)
        clip_buffer.stop(self.guild)

    def listen(self):
        clip_buffer.set_listener(self.guild, lambda user, pcm: self.heard.append(len(pcm)))

    def talk(self):
        self.sink.write(MagicMock(id=5, display_name="p"),
                        types.SimpleNamespace(pcm=b"\x10\x10" * 1920, packet=None))

    def test_clips_and_listener_share_it(self):
        self.listen()
        clip_buffer.start(self.client)
        self.talk()
        self.assertEqual(self.heard, [1920])
        self.assertIn("p", clip_buffer.get(self.guild).snapshot(5)[0])

    def test_turning_clips_off_keeps_no_audio(self):
        self.listen()
        clip_buffer.start(self.client)
        clip_buffer.set_enabled(self.guild, False)
        self.talk()
        self.assertEqual(len(self.heard), 1)
        self.assertIsNone(clip_buffer.get(self.guild))
        self.assertFalse(clip_buffer.buffers[1].tracks)
        clip_buffer.set_listener(self.guild, None)
        self.assertIsNone(self.sink)  # nobody needs it now

    def test_recordings_and_calls_can_take_it(self):
        self.listen()
        clip_buffer.start(self.client)
        self.assertTrue(clip_buffer.claim_receiver(self.guild))
        self.client.listen(MagicMock())
        self.assertFalse(clip_buffer.start(self.client))
        self.client.stop_listening()
        self.assertTrue(clip_buffer.start(self.client))


class FallingBehind(unittest.TestCase):
    """A worker that's late must not mistake that for a speaker pausing."""

    def test_only_real_gaps_are_filled(self):
        try:
            from utils.jarvis.worker import GAP, Speaker
        except ImportError:
            self.skipTest("needs numpy and onnxruntime")
        models = MagicMock(quiet=(None, None, None))
        speaker = Speaker(models, 100.0, Counter())
        for packet in range(50):  # one second of speech
            now = 100 + packet * 0.02
            speaker.add(b"\x10\x10" * 960, now)
            speaker.fill_gap(now)
        self.assertAlmostEqual(len(speaker.pending) / 16000, 1.0, delta=0.01)
        speaker.fill_gap(now + GAP / 2)
        self.assertAlmostEqual(len(speaker.pending) / 16000, 1.0, delta=0.01)
        speaker.fill_gap(now + 1)
        self.assertAlmostEqual(len(speaker.pending) / 16000, 2.0, delta=0.01)

    def test_listens_again_once_after_only_the_name(self):
        try:
            import numpy as np
            from utils.jarvis.worker import FRAME, Speaker
        except ImportError:
            self.skipTest("needs numpy and onnxruntime")
        speaker = Speaker(MagicMock(quiet=(None, None, None)), 0.0, Counter())
        # Loud frames are speech, and 9s are the wake word
        speaker.detector = MagicMock(score=lambda frame, positions: float(frame[0] == 9))
        vad = MagicMock(probability=lambda frame: float(frame[0] > 0))

        def say(*levels):
            speaker.pending = np.concatenate(
                [speaker.pending, *(np.full(FRAME, level, np.int16) for level in levels)])
            return speaker.step()

        patcher = patch("utils.jarvis.worker.SpeechDetector", return_value=vad)
        patcher.start()
        self.addCleanup(patcher.stop)
        quiet = [0] * 10
        self.assertIsNotNone(say(9, 1, *quiet))      # the end of the name
        self.assertIsNone(say(5, 5))                 # said while it's transcribed
        speaker.transcribed(nothing_said=True)
        audio, _, longer = say(*quiet)
        self.assertTrue(longer)
        self.assertIn(5, audio)
        self.assertIsNone(speaker.held)              # no third chance
        self.assertIsNone(say(5, 5, *quiet))
        self.assertIsNotNone(say(9, 5, 5, *quiet))   # until the name is said again
        speaker.transcribed(nothing_said=False)
        self.assertIsNone(say(5, 5, *quiet))
        # All said before the wake word fired: sent off, not waited on
        audio, _, longer = say(1, 2, 3, 4, 9, *quiet)
        self.assertEqual([x for x in audio[::FRAME] if x], [3, 4, 9])
        self.assertEqual([x for x in longer[0][::FRAME] if x], [1, 2, 3, 4, 9])
        # Saying the name again while it's waiting starts afresh
        speaker.transcribed(nothing_said=True)
        self.assertIsNone(say(0, 0, 9, 9))
        audio, _, longer = say(6, 6, 6, 6, 6, *quiet)
        self.assertEqual([x for x in audio[::FRAME] if x], [9, 9, 6, 6, 6, 6, 6])
        self.assertFalse(longer)


if __name__ == "__main__":
    unittest.main()
