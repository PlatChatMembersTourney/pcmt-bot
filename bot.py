import discord
from discord.ext import commands
from discord import app_commands
import os
from dotenv import load_dotenv

import match
import delete
import build_cmd
import asyncio
import base64
import binascii
import json
from data_helpers import list_regions, git_pull_all, region_season
from timezone import TZ_OFFSETS, set_user_tz
from dropdown import UpcomingView

load_dotenv()

intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)

# The only channel !gameimport works in (GAMEIMPORT_CHANNEL_ID in .env overrides it)
GAMEIMPORT_CHANNEL_ID = int(os.getenv("GAMEIMPORT_CHANNEL_ID", "1522406936044376115"))


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")


@bot.command()
async def sync(ctx):
    bot.tree.copy_global_to(guild=ctx.guild)
    synced = await bot.tree.sync(guild=ctx.guild)
    await ctx.send(f"Synced {len(synced)} command(s) to this server.")


@bot.command()
async def ping(ctx):
    await ctx.send("pong")


@bot.tree.command(name="timezone", description="Set your timezone for match scheduling")
@app_commands.describe(zone="Your timezone")
@app_commands.choices(zone=[app_commands.Choice(name=tz, value=tz) for tz in TZ_OFFSETS])
async def timezone(interaction: discord.Interaction, zone: app_commands.Choice[str]):
    set_user_tz(interaction.user.id, zone.value)
    await interaction.response.send_message(
        f"Your timezone is set to **{zone.value}**. Match times you enter will use this.",
        ephemeral=True)


@bot.tree.command(name="upcoming", description="Set up an upcoming game")
async def upcoming(interaction: discord.Interaction):
    if not list_regions():
        await interaction.response.send_message("No regions found under events/.", ephemeral=True)
        return
    view = UpcomingView(interaction.user.id)
    await interaction.response.send_message(view.prompt(), view=view, ephemeral=True)


@bot.tree.command(name="match", description="Fill in a played game from tracker links")
async def match_cmd(interaction: discord.Interaction):
    await match.start(interaction)


def parse_gameimport(payload):
    """The !gameimport payload (base64 of a JSON object) -> (region, season, match_id, veto, urls, stream).
    Raises ValueError with a message for the user."""
    text = payload.strip().strip("`").strip()  # people may paste it inside a code block
    text = "".join(text.split())  # and with line breaks
    try:
        # standard or URL-safe base64, padding optional
        raw = base64.urlsafe_b64decode(text.replace("+", "-").replace("/", "_") + "=" * (-len(text) % 4))
        data = json.loads(raw.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise ValueError("That isn't base64-encoded JSON.")
    if not isinstance(data, dict):
        raise ValueError("The JSON should be an object with event, matchId, veto, trackerLinks and streamLink.")

    event_id, match_id = data.get("event"), data.get("matchId")
    if not isinstance(event_id, str) or not isinstance(match_id, str):
        raise ValueError("`event` and `matchId` are required, e.g. `\"event\": \"s4-na\"`.")
    found = region_season(event_id)
    if not found:
        raise ValueError(f"No event `{event_id}` in events.json.")
    links = data.get("trackerLinks")
    if not isinstance(links, list) or not links or not all(isinstance(u, str) for u in links):
        raise ValueError("`trackerLinks` should be a list of tracker.gg match links, one per map.")
    veto, stream = data.get("veto") or "", data.get("streamLink") or ""
    if not isinstance(veto, str) or not isinstance(stream, str):
        raise ValueError("`veto` and `streamLink` should be text.")

    region, season = found
    return region, season, match_id, veto.strip(), [u.strip() for u in links if u.strip()], stream.strip()


@bot.command(name="gameimport")
async def gameimport(ctx, *, payload: str = ""):
    """!gameimport <base64 JSON>: fill in a played game, the same as /match."""
    if ctx.channel.id != GAMEIMPORT_CHANNEL_ID:
        return
    if not payload:
        await ctx.reply("Usage: `!gameimport <base64-encoded JSON>`")
        return
    try:
        args = parse_gameimport(payload)
    except ValueError as e:
        await ctx.reply(str(e))
        return
    async with ctx.typing():
        try:
            summary = await match.import_played_match(*args)
        except match.ImportFailed as e:
            await ctx.reply(str(e))
            return
    await ctx.send(summary)


@bot.tree.command(name="delete", description="Delete a scheduled game that hasn't been played")
async def delete_cmd(interaction: discord.Interaction):
    await delete.start(interaction)


@bot.tree.command(name="build", description="Rebuild a season's stats and standings from existing games")
async def build_command(interaction: discord.Interaction):
    await build_cmd.start(interaction)


@bot.tree.command(name="pull", description="Pull latest data (pcmt2) + bot code — run before /build")
async def pull_command(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    loop = asyncio.get_running_loop()
    summary = await loop.run_in_executor(None, git_pull_all)
    await interaction.followup.send(f"**Pull result:**\n{summary}", ephemeral=True)


bot.run(os.getenv("DISCORD_TOKEN"))