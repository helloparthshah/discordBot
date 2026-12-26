# discordBot
 A discord bot for personal servers


## Voice assistant

`/jarvis enabled:true` makes the bot listen for "Hey Jarvis" in its voice channel. It is off by default, and off again after a restart. Set it up once with:

    pip install -r requirements.txt
    python tools/fetch_jarvis_models.py

It can play a song, skip, pause, resume, stop, change the volume, play a soundboard sound and clip the last 30 seconds. Anything else is sent to OpenAI as text, which needs `OPENAI_API_KEY` in `.env`; `OPENAI_MODEL` picks another model.

Speech is handled on this machine by a separate process that uses about 400MB of memory. The bot saves no audio or transcripts. openWakeWord's pretrained "hey jarvis" model is licensed for non-commercial use only.
