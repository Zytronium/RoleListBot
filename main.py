import json
import asyncio
from pathlib import Path
import signal
from dotenv import load_dotenv
import os

import discord
from discord.ext import tasks, commands

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
DEFAULT_CHANNEL_ID = int(os.getenv("CHANNEL_ID"))
RESPONDER_ROLE_ID = int(os.getenv("RESPONDER_ROLE_ID"))

STATE_PATH = Path("state.json")

intents = discord.Intents.default()
intents.members = True
intents.presences = True

bot = commands.Bot(command_prefix="!", intents=intents)

# state now restricts to allowed role ids list
state = {
    "message_id": None,
    "channel_id": DEFAULT_CHANNEL_ID,
    "allowed_role_ids": [1329987646583214175, 1430730120280277218, 1429648921206194366, 1429648392723628187, 1332741117183266856],  # only members with these roles are valid responders
    "responder_role_id": RESPONDER_ROLE_ID
}



def load_state():
    if STATE_PATH.exists():
        with STATE_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
            state.update(data)


def save_state():
    with STATE_PATH.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def is_online(member: discord.Member):
    return bool(member.status and member.status in (discord.Status.online,
                                                               discord.Status.idle,
                                                               discord.Status.dnd))


def is_valid_responder(member: discord.Member):
    role_ids = {r.id for r in member.roles}
    return (
        state["responder_role_id"] in role_ids
        and (not state["allowed_role_ids"] or any(r in role_ids for r in state["allowed_role_ids"]))
        and is_online(member)
    )


async def get_responders(guild: discord.Guild):
    # ensure members are cached; with large guilds you may need to fetch members
    return [m for m in guild.members if is_valid_responder(m)]


def build_embed_from_list(responders):
    total = len(responders)
    shown = responders[:32]
    if shown:
        # silent mentions rely on AllowedMentions.none() when sending/editing
        lines = [m.mention for m in shown]
        desc = "\n".join(lines)
    else:
        desc = "None online"

    if total > 32:
        desc += f"\n(and **{total - 32}** more...)"

    embed = discord.Embed(title="Distress Call Responders Online",
                          description=desc)
    embed.set_footer(text="Updates every minute")
    return embed


@bot.event
async def on_ready():
    load_state()
    print("Ready. Loaded state:", state)
    # try recover the message if possible
    if state["channel_id"] and state["message_id"]:
        try:
            ch = bot.get_channel(state["channel_id"]) or await bot.fetch_channel(state["channel_id"])
            msg = await ch.fetch_message(state["message_id"])
            bot.status_message = msg
            print("Recovered existing status message:", msg.id)
        except Exception as e:
            print("Could not recover message:", e)
            bot.status_message = None
    else:
        bot.status_message = None

    # start updater loop
    if not updater.is_running():
        updater.start()

    # register signal handlers on the running loop so shutdown() runs cleanly
    try:
        loop = asyncio.get_running_loop()
        def _schedule_shutdown():
            asyncio.create_task(shutdown())
        for s in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(s, _schedule_shutdown)
            except (NotImplementedError, ValueError):
                # on some platforms add_signal_handler is unsupported (e.g., Windows)
                pass
    except RuntimeError:
        # no running loop (should not happen inside on_ready)
        pass


@tasks.loop(seconds=60)
async def updater():
    # choose a guild. This assumes bot is only in one guild or you intend guilds[0]
    if not bot.guilds:
        return
    guild = bot.guilds[0]
    channel = None

    # determine target channel: prefer persisted channel_id; otherwise if existing message has one use that;
    # otherwise use the first text channel in guild where bot can send messages.
    if state["channel_id"]:
        channel = bot.get_channel(state["channel_id"]) or await bot.fetch_channel(state["channel_id"])
    elif getattr(bot, "status_message", None):
        channel = bot.status_message.channel
        state["channel_id"] = channel.id
        save_state()
    else:
        # fallback: find first sendable text channel
        for ch in guild.text_channels:
            if ch.permissions_for(guild.me).send_messages:
                channel = ch
                state["channel_id"] = ch.id
                save_state()
                break

    if channel is None:
        return

    responders = await get_responders(guild)
    embed = build_embed_from_list(responders)

    allowed = discord.AllowedMentions.none()

    # If we already have a message to edit, try edit it.
    if getattr(bot, "status_message", None):
        try:
            await bot.status_message.edit(embed=embed, allowed_mentions=allowed)
            return
        except Exception as e:
            # couldn't edit (maybe deleted). clear and create a new one below.
            print("Failed to edit existing message:", e)
            bot.status_message = None

    # create a new message and persist its id
    try:
        msg = await channel.send(embed=embed, allowed_mentions=allowed)
        bot.status_message = msg
        state["message_id"] = msg.id
        state["channel_id"] = channel.id
        save_state()
        print("Created and saved new status message:", msg.id)
    except Exception as e:
        print("Failed to send status message:", e)


# Admin-only commands to manage filters and responder role
@bot.command(name="allowrole")
@commands.has_permissions(administrator=True)
async def allow_role(ctx, role: discord.Role):
    if role.id in state["allowed_role_ids"]:
        await ctx.send(f"{role.name} already allowed")
        return
    state["allowed_role_ids"].append(role.id)
    save_state()
    await ctx.send(f"Allowed role: {role.name}")


@bot.command(name="unallowrole")
@commands.has_permissions(administrator=True)
async def unallow_role(ctx, role: discord.Role):
    if role.id not in state["allowed_role_ids"]:
        await ctx.send(f"{role.name} not in allowed list")
        return
    state["allowed_role_ids"].remove(role.id)
    save_state()
    await ctx.send(f"Removed allowed role: {role.name}")


@bot.command(name="setresponder")
@commands.has_permissions(administrator=True)
async def set_responder(ctx, role: discord.Role):
    state["responder_role_id"] = role.id
    save_state()
    await ctx.send(f"Responder role set to: {role.name}")


@bot.command(name="forcerecreate")
@commands.has_permissions(administrator=True)
async def forcerecreate(ctx):
    # deletes stored message id so updater will create new message on next loop
    state["message_id"] = None
    save_state()
    bot.status_message = None
    await ctx.send("Will recreate the status message on next update.")


# optional helpful command to show current persisted settings
@bot.command(name="showsettings")
@commands.has_permissions(administrator=True)
async def show_settings(ctx):
    roles = [ctx.guild.get_role(rid).name or str(rid) for rid in state["allowed_role_ids"]]
    responder = ctx.guild.get_role(state["responder_role_id"])
    await ctx.send(
        f"Responder role: {responder.name if responder else state['responder_role_id']}\n"
        f"Allowed roles: {roles}\n"
        f"Channel id: {state['channel_id']}\n"
        f"Message id: {state['message_id']}"
    )


# save on clean shutdown
async def shutdown():
    save_state()
    await bot.close()


if __name__ == "__main__":
    load_state()
    bot.run(TOKEN)
