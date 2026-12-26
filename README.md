# discordBot
 A discord bot for personal servers


## Voice assistant

`/jarvis enabled:true` makes the bot listen for "Jarvis" (or "Hey Jarvis") in its voice channel. It is off by default, and each server's setting is remembered after a restart (in `data/jarvis.json`). Set it up once with:

    pip install -r requirements.txt
    python tools/fetch_jarvis_models.py

It can play a song, skip, pause, resume, stop, change the volume, play a soundboard sound and clip the last 30 seconds. "Play" and a sound's exact name plays the sound; say "the song", the artist or "on YouTube" for the song. Anything else is sent to OpenAI as text, along with the names of the server's sounds. It answers, searches the web (about a cent a search), or carries out the same commands, and can post a message in a channel for someone who could post there themselves. This needs `OPENAI_API_KEY` in `.env`; `OPENAI_MODEL` picks another model.

Speech is handled on this machine by a separate process that uses about 400MB of memory. The bot saves no audio or transcripts. The wake word model is `jarvis_v1` from the community collection fwartner/home-assistant-wakewords-collection, which is MIT licensed but lists that model's own terms as unclear.
