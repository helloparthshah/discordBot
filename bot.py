#!/usr/bin/python3
import logging
import os
import re
import discord
from discord.ext import commands
from dotenv import load_dotenv
import traceback

load_dotenv()
TOKEN = os.getenv('DISCORD_TOKEN')

intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix=commands.when_mentioned, intents=intents)

if not discord.opus.is_loaded:
    discord.opus.load_opus()


# Who ran what. Its own handler, written straight to stderr, so the lines reach
# the journal immediately (print() output can sit in a buffer under systemd).
command_log = logging.getLogger("command_log")
command_log.setLevel(logging.INFO)
command_log.propagate = False
if not command_log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("[COMMAND] %(message)s"))
    command_log.addHandler(_handler)

MAX_OPTION_LENGTH = 300


def describe_option(value) -> str:
    """One option as a single, bounded line of text."""
    if isinstance(value, discord.Attachment):
        value = f"{value.filename} {value.url}"
    elif isinstance(value, (discord.Member, discord.User)):
        value = f"@{value.name} ({value.id})"
    # repr keeps newlines in user text from faking extra log lines
    text = repr(str(value))
    if len(text) > MAX_OPTION_LENGTH:
        text = text[:MAX_OPTION_LENGTH] + "..."
    return text


# listen() rather than event(): this only observes, so it can't block a command
@bot.listen("on_interaction")
async def log_command(interaction: discord.Interaction):
    if interaction.type is not discord.InteractionType.application_command:
        return
    name = interaction.command.qualified_name if interaction.command else "unknown"
    options = " ".join(
        f"{key}={describe_option(value)}" for key, value in interaction.namespace)
    command_log.info(
        "%r (%s) used /%s %s| server=%r channel=%r (%s)",
        interaction.user.name, interaction.user.id, name,
        options + " " if options else "",
        str(interaction.guild), str(interaction.channel), interaction.channel_id)


@bot.event
async def on_ready() -> None:
    print("Syncing command list")
    await bot.tree.sync()
    print("Bot is ready!")
    await bot.change_presence(activity=discord.Game(name=f"/help"))


def group_name(command) -> str:
    """The cog a command came from, tidied up for display."""
    cog = getattr(command, "binding", None)
    if cog is None:
        return "General"
    name = type(cog).__name__.removesuffix("Commands") or "General"
    # CamelCase -> spaced words
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)


@bot.tree.command(name="help", description="View all of the commands")
async def help(interaction: discord.Interaction):
    groups: dict[str, list[str]] = {}
    for command in bot.tree.walk_commands():
        if isinstance(command, discord.app_commands.Group):
            continue
        line = f"`/{command.qualified_name}` — {command.description or 'No description'}"
        groups.setdefault(group_name(command), []).append(line)

    # Everything goes in the description rather than one field per command:
    # embeds allow only 25 fields, and this bot passed that.
    sections = []
    for name in sorted(groups):
        sections.append(f"**{name}**\n" + "\n".join(sorted(groups[name])))
    description = "\n\n".join(sections)

    if len(description) > 4096:
        description = description[:4050].rsplit("\n", 1)[0] + "\n…and more"

    embed = discord.Embed(title="Help", color=0x00ff00, description=description)
    await interaction.response.send_message(embed=embed)
    


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    traceback.print_exception(error)
    if not ctx.responded:
        await ctx.send_message("Something went wrong.")


# @listen()
# async def on_message_create(event):
#     mention = str(bot.user.id)
#     if mention in event.message.content:
#         embed = interactions.Embed(
#             title="Thank you for using my bot",
#             description=f"I am a bot created by {bot.owner}",)
#         await event.message.channel.send(embed=embed)


@bot.event
async def setup_hook():
    print("Setting Up...")
    # extension_names = [m.name for m in pkgutil.iter_modules(
    #     ["commands"], prefix="commands.")]
    # for extension in extension_names:
    #     await bot.load_extension(extension)
    await bot.load_extension("commands.soundboard")
    await bot.load_extension("commands.extras")
    # await bot.load_extension("commands.tts")
    await bot.load_extension("commands.music")
    await bot.load_extension("commands.hashiruCommands")
    # await bot.load_extension("commands.llm")
    await bot.load_extension("commands.imageUtils")
    await bot.load_extension("commands.voiceUtils")
    await bot.load_extension("commands.recording")
    await bot.load_extension("commands.call")
    await bot.load_extension("commands.clip")
    await bot.load_extension("commands.jarvis")

bot.run(TOKEN)
