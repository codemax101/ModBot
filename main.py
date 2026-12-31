"""Discord moderation bot (discord.py 2.x, Python 3.10+)."""
import os
import re
import sqlite3
import time
from collections import defaultdict, deque
from datetime import timedelta

import discord
from discord import app_commands
from discord.ext import commands

from webserver import keep_alive

# ---------- Settings ----------
BANNED_WORDS = {"badword1", "badword2"}  # replace with your own
BLOCK_INVITES = True
SPAM_LIMIT, SPAM_WINDOW = 5, 6           # 5 messages in 6 seconds
SPAM_TIMEOUT = timedelta(minutes=5)

INVITE_RE = re.compile(r"(discord\.gg|discord(app)?\.com/invite)/\S+", re.I)

# ---------- Database ----------
db = sqlite3.connect("modbot.db")
db.executescript("""
CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY, guild_id INTEGER, user_id INTEGER,
    mod_id INTEGER, reason TEXT, created INTEGER);
CREATE TABLE IF NOT EXISTS config (guild_id INTEGER PRIMARY KEY, log_channel INTEGER);
""")


class ModBot(commands.Bot):
    async def setup_hook(self):
        await self.tree.sync()


intents = discord.Intents.default()
intents.message_content = True
intents.members = True
bot = ModBot(command_prefix="!", intents=intents,
             allowed_mentions=discord.AllowedMentions.none())
recent = defaultdict(deque)  # (guild_id, user_id) -> message times


# ---------- Helpers ----------
async def log(guild: discord.Guild, action: str, target, moderator, reason: str):
    row = db.execute("SELECT log_channel FROM config WHERE guild_id=?", (guild.id,)).fetchone()
    channel = guild.get_channel(row[0]) if row else None
    if not channel:
        return
    embed = discord.Embed(title=action, color=discord.Color.orange(), timestamp=discord.utils.utcnow())
    embed.add_field(name="Target", value=f"{target.mention} ({target.id})")
    embed.add_field(name="Moderator", value=moderator.mention)
    embed.add_field(name="Reason", value=reason[:1024], inline=False)
    try:
        await channel.send(embed=embed)
    except discord.HTTPException:
        pass


async def can_act(interaction: discord.Interaction, target: discord.abc.User) -> bool:
    """Enforce role hierarchy so mods can't act on equals or superiors."""
    guild, mod = interaction.guild, interaction.user
    problem = None
    if target.id in (mod.id, bot.user.id, guild.owner_id):
        problem = "You can't use this on yourself, the bot, or the server owner."
    elif isinstance(target, discord.Member):
        if mod.id != guild.owner_id and target.top_role >= mod.top_role:
            problem = "That member's role is equal to or higher than yours."
        elif target.top_role >= guild.me.top_role:
            problem = "That member's role is equal to or higher than mine."
    if problem:
        await interaction.response.send_message(problem, ephemeral=True)
    return problem is None


async def notify(user, text: str):
    try:
        await user.send(text)
    except discord.HTTPException:
        pass  # DMs closed


def mod_command(**perms):
    """Guild-only command that requires the given permissions."""
    def wrap(func):
        func = app_commands.checks.has_permissions(**perms)(func)
        func = app_commands.default_permissions(**perms)(func)
        return app_commands.guild_only()(func)
    return wrap


async def done(interaction, action, target, reason):
    await interaction.followup.send(f"{action}: {target.mention}. Reason: {reason}")
    await log(interaction.guild, action, target, interaction.user, reason)


# ---------- Commands ----------
@bot.tree.command(description="Set the moderation log channel")
@mod_command(manage_guild=True)
async def setlog(interaction: discord.Interaction, channel: discord.TextChannel):
    with db:
        db.execute("INSERT OR REPLACE INTO config VALUES (?, ?)", (interaction.guild_id, channel.id))
    await interaction.response.send_message(f"Logging to {channel.mention}.", ephemeral=True)


@bot.tree.command(description="Kick a member")
@mod_command(kick_members=True)
async def kick(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason given"):
    if not await can_act(interaction, member):
        return
    await interaction.response.defer()
    await notify(member, f"You were kicked from {interaction.guild.name}: {reason}")
    await member.kick(reason=f"{interaction.user}: {reason}"[:512])
    await done(interaction, "Kick", member, reason)


@bot.tree.command(description="Ban a user")
@mod_command(ban_members=True)
async def ban(interaction: discord.Interaction, user: discord.User,
              reason: str = "No reason given",
              delete_days: app_commands.Range[int, 0, 7] = 0):
    target = interaction.guild.get_member(user.id) or user
    if not await can_act(interaction, target):
        return
    await interaction.response.defer()
    await notify(user, f"You were banned from {interaction.guild.name}: {reason}")
    await interaction.guild.ban(user, reason=f"{interaction.user}: {reason}"[:512],
                                delete_message_seconds=delete_days * 86400)
    await done(interaction, "Ban", user, reason)


@bot.tree.command(description="Unban a user (paste their ID)")
@mod_command(ban_members=True)
async def unban(interaction: discord.Interaction, user: discord.User, reason: str = "No reason given"):
    await interaction.response.defer()
    await interaction.guild.unban(user, reason=f"{interaction.user}: {reason}"[:512])
    await done(interaction, "Unban", user, reason)


@bot.tree.command(description="Time out a member")
@mod_command(moderate_members=True)
async def timeout(interaction: discord.Interaction, member: discord.Member,
                  minutes: app_commands.Range[int, 1, 40320], reason: str = "No reason given"):
    if not await can_act(interaction, member):
        return
    await interaction.response.defer()
    await member.timeout(timedelta(minutes=minutes), reason=f"{interaction.user}: {reason}"[:512])
    await done(interaction, f"Timeout ({minutes} min)", member, reason)


@bot.tree.command(description="Remove a member's timeout")
@mod_command(moderate_members=True)
async def untimeout(interaction: discord.Interaction, member: discord.Member):
    if not await can_act(interaction, member):
        return
    await interaction.response.defer()
    await member.timeout(None, reason=f"Removed by {interaction.user}")
    await done(interaction, "Timeout removed", member, "Manual removal")


@bot.tree.command(description="Warn a member")
@mod_command(moderate_members=True)
async def warn(interaction: discord.Interaction, member: discord.Member, reason: str):
    if not await can_act(interaction, member):
        return
    await interaction.response.defer()
    with db:
        db.execute("INSERT INTO warnings (guild_id, user_id, mod_id, reason, created) VALUES (?,?,?,?,?)",
                   (interaction.guild_id, member.id, interaction.user.id, reason, int(time.time())))
    await notify(member, f"You were warned in {interaction.guild.name}: {reason}")
    await done(interaction, "Warning", member, reason)


@bot.tree.command(description="Show a member's warnings")
@mod_command(moderate_members=True)
async def warnings(interaction: discord.Interaction, member: discord.Member):
    rows = db.execute("SELECT reason, created FROM warnings WHERE guild_id=? AND user_id=? "
                      "ORDER BY id DESC LIMIT 10", (interaction.guild_id, member.id)).fetchall()
    text = "\n".join(f"<t:{created}:d> {reason[:150]}" for reason, created in rows) or "No warnings."
    await interaction.response.send_message(text, ephemeral=True)


@bot.tree.command(description="Clear a member's warnings")
@mod_command(manage_guild=True)
async def clearwarnings(interaction: discord.Interaction, member: discord.Member):
    with db:
        count = db.execute("DELETE FROM warnings WHERE guild_id=? AND user_id=?",
                           (interaction.guild_id, member.id)).rowcount
    await interaction.response.send_message(f"Cleared {count} warning(s).", ephemeral=True)
    await log(interaction.guild, "Warnings cleared", member, interaction.user, f"{count} removed")


@bot.tree.command(description="Delete recent messages in this channel")
@mod_command(manage_messages=True)
async def purge(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)
    await interaction.followup.send(f"Deleted {len(deleted)} messages.", ephemeral=True)


@bot.tree.command(description="Set slowmode in this channel (0 turns it off)")
@mod_command(manage_channels=True)
async def slowmode(interaction: discord.Interaction, seconds: app_commands.Range[int, 0, 21600]):
    await interaction.channel.edit(slowmode_delay=seconds)
    await interaction.response.send_message(f"Slowmode set to {seconds}s.")


@bot.tree.command(description="Lock or unlock this channel")
@mod_command(manage_channels=True)
async def lock(interaction: discord.Interaction, locked: bool):
    role = interaction.guild.default_role
    overwrite = interaction.channel.overwrites_for(role)
    overwrite.send_messages = False if locked else None
    await interaction.channel.set_permissions(role, overwrite=overwrite)
    await interaction.response.send_message("Channel locked." if locked else "Channel unlocked.")


# ---------- Auto-moderation ----------
async def automod(message: discord.Message, check_spam: bool):
    author = message.author
    if not message.guild or author.bot or not isinstance(author, discord.Member):
        return
    if author.guild_permissions.manage_messages:
        return

    reason = None
    words = set(re.findall(r"\w+", message.content.lower()))
    if words & BANNED_WORDS:
        reason = "Banned word"
    elif BLOCK_INVITES and INVITE_RE.search(message.content):
        reason = "Invite link"

    spamming = False
    if check_spam:
        times = recent[(message.guild.id, author.id)]
        now = time.monotonic()
        times.append(now)
        while now - times[0] > SPAM_WINDOW:
            times.popleft()
        if len(times) >= SPAM_LIMIT:
            spamming, reason = True, "Spamming"
            times.clear()

    if not reason:
        return
    try:
        await message.delete()
        if spamming:
            await author.timeout(SPAM_TIMEOUT, reason="Auto-mod: spam")
        else:
            await message.channel.send(f"{author.mention}, message removed: {reason}.", delete_after=5)
    except discord.HTTPException:
        return  # missing permissions or message already gone
    await log(message.guild, "Auto-mod", author, message.guild.me, reason)


@bot.event
async def on_message(message: discord.Message):
    await automod(message, check_spam=True)


@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    if before.content != after.content:
        await automod(after, check_spam=False)


# ---------- Errors and startup ----------
@bot.tree.error
async def on_app_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    original = getattr(error, "original", error)
    if isinstance(error, app_commands.MissingPermissions):
        text = "You don't have permission to do that."
    elif isinstance(original, discord.Forbidden):
        text = "I'm missing permissions. Check my role and its position."
    elif isinstance(original, discord.NotFound):
        text = "Not found (is that user actually banned?)."
    else:
        text = "Something went wrong. Check the console."
        print(repr(original))
    send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
    await send(text, ephemeral=True)


token = os.getenv("DT")
if not token:
    raise SystemExit("Set the DISCORD_TOKEN environment variable first.")
keep_alive()
bot.run(token)
