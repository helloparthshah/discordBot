import asyncio

import discord
from discord import app_commands
from discord.ext import commands

from utils import chat_server

class HashiruCommands(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.current_voice_channel = {}
        self.deafened_channel = {1030766503949254656:1297374877656940587}
    
    @app_commands.command(name="update_deafened_channel", description="Update the channel to move deafened users to")
    @app_commands.describe(
        channel="The channel to move deafened users to",
    )
    async def update_deafened_channel(self, inter: discord.Interaction, channel: discord.VoiceChannel):
        self.deafened_channel[inter.guild.id] = channel.id
        await inter.response.send_message("Updated the channel to move deafened users")
    
    @app_commands.command(name="chat", description="Chat with LLMs")
    @app_commands.describe(
        prompt="The prompt to send to the LLM",
    )
    async def chat(self, inter: discord.Interaction, prompt: str):
        await inter.response.defer()
        try:
            # in a thread: a slow or missing server would stall the whole bot
            response_text = await asyncio.to_thread(
                chat_server.ask, prompt, inter.guild.id, inter.user.name)
        except chat_server.ChatError as exc:
            return await inter.followup.send(f"Error: {exc}")
        # split into chunks of 2000 characters
        for i in range(0, len(response_text), 2000):
            await inter.followup.send(response_text[i:i + 2000])
    
    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if not member.voice:
            return
        if member.voice.self_deaf:
            guild = member.guild
            voice_channel = guild.get_channel(self.deafened_channel.get(guild.id))
            # check if already in the channel
            if member.voice.channel == voice_channel:
                return
            if voice_channel is None:
                return
            self.current_voice_channel[member.id] = member.voice.channel
            
            await member.move_to(voice_channel)
        else:
            if member.id in self.current_voice_channel:
                await member.move_to(self.current_voice_channel[member.id])
                self.current_voice_channel.pop(member.id, None)

async def setup(bot):
    print("Adding HashiruCommands")
    await bot.add_cog(HashiruCommands(bot))


async def teardown(bot):
    print("Unloaded HashiruCommands")