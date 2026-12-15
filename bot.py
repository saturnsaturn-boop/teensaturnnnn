
import os
import random
import sqlite3
import asyncio
from datetime import datetime, timezone, timedelta

import discord
from discord import app_commands
from discord.ext import commands
from aiohttp import web

TOKEN = os.getenv("DISCORD_TOKEN")
PORT = int(os.getenv("PORT", "10000"))
DB_PATH = os.getenv("DATABASE_PATH", "teensaturn.sqlite3")

if not TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN environment variable.")

intents = discord.Intents.default()
intents.members = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)

db = sqlite3.connect(DB_PATH)
db.execute("""
CREATE TABLE IF NOT EXISTS warnings (
    guild_id INTEGER,
    user_id INTEGER,
    moderator_id INTEGER,
    reason TEXT
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS balances (
    guild_id INTEGER,
    user_id INTEGER,
    coins INTEGER DEFAULT 0,
    last_daily TEXT,
    PRIMARY KEY (guild_id, user_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS settings (
    guild_id INTEGER,
    name TEXT,
    value TEXT,
    PRIMARY KEY (guild_id, name)
)
""")
db.commit()


def get_setting(guild_id, name):
    result = db.execute(
        "SELECT value FROM settings WHERE guild_id=? AND name=?",
        (guild_id, name)
    ).fetchone()
    return result[0] if result else None


def set_setting(guild_id, name, value):
    db.execute(
        "INSERT OR REPLACE INTO settings VALUES (?, ?, ?)",
        (guild_id, name, str(value))
    )
    db.commit()


def get_balance(guild_id, user_id):
    result = db.execute(
        "SELECT coins FROM balances WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone()
    return result[0] if result else 0


def add_coins(guild_id, user_id, amount):
    db.execute("""
        INSERT INTO balances (guild_id, user_id, coins)
        VALUES (?, ?, ?)
        ON CONFLICT(guild_id, user_id)
        DO UPDATE SET coins = coins + excluded.coins
    """, (guild_id, user_id, amount))
    db.commit()


async def log_action(guild, message):
    channel_id = get_setting(guild.id, "logs")
    if not channel_id:
        return

    channel = guild.get_channel(int(channel_id))
    if channel:
        try:
            await channel.send(message)
        except discord.HTTPException:
            pass


# ---------------- STARTUP ----------------

@bot.event
async def on_ready():
    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as error:
        print("Sync error:", error)

    print(f"🌌 {bot.user} is online!")


@bot.event
async def on_member_join(member):
    channel_id = get_setting(member.guild.id, "welcome")
    if channel_id:
        channel = member.guild.get_channel(int(channel_id))
        if channel:
            await channel.send(
                f"🌌 Welcome {member.mention} to **{member.guild.name}**!"
            )

    await log_action(member.guild, f"📥 {member} joined.")


@bot.event
async def on_member_remove(member):
    await log_action(member.guild, f"📤 {member} left.")


# ---------------- MODERATION ----------------

@bot.tree.command(name="ban", description="Ban a member")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction: discord.Interaction, member: discord.Member,
              reason: str = "No reason provided"):
    await member.ban(reason=reason)
    await interaction.response.send_message(
        f"🔨 Banned {member.mention}. Reason: {reason}"
    )
    await log_action(interaction.guild, f"🔨 {member} banned: {reason}")


@bot.tree.command(name="kick", description="Kick a member")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(interaction: discord.Interaction, member: discord.Member,
               reason: str = "No reason provided"):
    await member.kick(reason=reason)
    await interaction.response.send_message(
        f"👢 Kicked {member.mention}. Reason: {reason}"
    )
    await log_action(interaction.guild, f"👢 {member} kicked: {reason}")


@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout(interaction: discord.Interaction, member: discord.Member,
                  minutes: app_commands.Range[int, 1, 40320],
                  reason: str = "No reason provided"):
    await member.timeout(timedelta(minutes=minutes), reason=reason)
    await interaction.response.send_message(
        f"⏱️ Timed out {member.mention} for {minutes} minutes."
    )
    await log_action(interaction.guild, f"⏱️ {member} timed out: {reason}")


@bot.tree.command(name="untimeout", description="Remove a timeout")
@app_commands.checks.has_permissions(moderate_members=True)
async def untimeout(interaction: discord.Interaction, member: discord.Member):
    await member.timeout(None)
    await interaction.response.send_message(
        f"✅ Removed timeout for {member.mention}."
    )


@bot.tree.command(name="warn", description="Warn a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def warn(interaction: discord.Interaction, member: discord.Member,
               reason: str = "No reason provided"):
    db.execute(
        "INSERT INTO warnings VALUES (?, ?, ?, ?)",
        (interaction.guild.id, member.id, interaction.user.id, reason)
    )
    db.commit()

    await interaction.response.send_message(
        f"⚠️ Warned {member.mention}. Reason: {reason}"
    )
    await log_action(interaction.guild, f"⚠️ {member} warned: {reason}")


@bot.tree.command(name="warnings", description="View member warnings")
@app_commands.checks.has_permissions(moderate_members=True)
async def warnings(interaction: discord.Interaction, member: discord.Member):
    rows = db.execute(
        "SELECT reason FROM warnings WHERE guild_id=? AND user_id=?",
        (interaction.guild.id, member.id)
    ).fetchall()

    if not rows:
        return await interaction.response.send_message(
            "✅ No warnings found."
        )

    result = "\n".join(
        f"{i + 1}. {row[0]}" for i, row in enumerate(rows)
    )
    await interaction.response.send_message(
        f"Warnings for {member.mention}:\n{result}"
    )


@bot.tree.command(name="clearwarnings", description="Clear member warnings")
@app_commands.checks.has_permissions(moderate_members=True)
async def clearwarnings(interaction: discord.Interaction, member: discord.Member):
    db.execute(
        "DELETE FROM warnings WHERE guild_id=? AND user_id=?",
        (interaction.guild.id, member.id)
    )
    db.commit()
    await interaction.response.send_message(
        f"✅ Cleared warnings for {member.mention}."
    )


@bot.tree.command(name="clear", description="Delete messages")
@app_commands.checks.has_permissions(manage_messages=True)
async def clear(interaction: discord.Interaction,
                amount: app_commands.Range[int, 1, 100]):
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)
    await interaction.followup.send(f"🧹 Deleted {len(deleted)} messages.")


# ---------------- LOCK / UNLOCK ----------------

@bot.tree.command(name="lock", description="Lock all server channels")
@app_commands.checks.has_permissions(manage_channels=True)
async def lock(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    everyone = guild.default_role
    count = 0

    for channel in guild.channels:
        overwrite = channel.overwrites_for(everyone)
        overwrite.send_messages = False
        overwrite.send_messages_in_threads = False
        overwrite.create_public_threads = False
        overwrite.create_private_threads = False
        overwrite.manage_webhooks = False

        try:
            await channel.set_permissions(everyone, overwrite=overwrite)
            count += 1
        except discord.HTTPException:
            pass

    await interaction.followup.send(
        f"🔒 Locked {count} channels for @everyone."
    )
    await log_action(guild, f"🔒 Server locked by {interaction.user}.")


@bot.tree.command(name="unlock", description="Unlock all server channels")
@app_commands.checks.has_permissions(manage_channels=True)
async def unlock(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    everyone = guild.default_role
    count = 0

    for channel in guild.channels:
        overwrite = channel.overwrites_for(everyone)
        overwrite.send_messages = None
        overwrite.send_messages_in_threads = None
        overwrite.create_public_threads = None
        overwrite.create_private_threads = None
        overwrite.manage_webhooks = None

        try:
            await channel.set_permissions(everyone, overwrite=overwrite)
            count += 1
        except discord.HTTPException:
            pass

    await interaction.followup.send(
        f"🔓 Unlocked {count} channels. Custom previous @everyone "
        "permissions may need to be restored manually."
    )
    await log_action(guild, f"🔓 Server unlocked by {interaction.user}.")


# ---------------- ROLES ----------------

@bot.tree.command(name="addrole", description="Give a member a role")
@app_commands.checks.has_permissions(manage_roles=True)
async def addrole(interaction: discord.Interaction, member: discord.Member,
                  role: discord.Role):
    await member.add_roles(role)
    await interaction.response.send_message(
        f"✅ Gave {role.mention} to {member.mention}."
    )


@bot.tree.command(name="removerole", description="Remove a member's role")
@app_commands.checks.has_permissions(manage_roles=True)
async def removerole(interaction: discord.Interaction, member: discord.Member,
                     role: discord.Role):
    await member.remove_roles(role)
    await interaction.response.send_message(
        f"✅ Removed {role.mention} from {member.mention}."
    )


@bot.tree.command(name="createrole", description="Create a role")
@app_commands.checks.has_permissions(manage_roles=True)
async def createrole(interaction: discord.Interaction, name: str):
    role = await interaction.guild.create_role(name=name)
    await interaction.response.send_message(f"✅ Created **{role.name}**.")


@bot.tree.command(name="deleterole", description="Delete a role")
@app_commands.checks.has_permissions(manage_roles=True)
async def deleterole(interaction: discord.Interaction, role: discord.Role):
    name = role.name
    await role.delete()
    await interaction.response.send_message(f"🗑️ Deleted **{name}**.")


# ---------------- SERVER SETTINGS ----------------

@bot.tree.command(name="setlogs", description="Choose the logs channel")
@app_commands.checks.has_permissions(manage_guild=True)
async def setlogs(interaction: discord.Interaction, channel: discord.TextChannel):
    set_setting(interaction.guild.id, "logs", channel.id)
    await interaction.response.send_message(
        f"✅ Logs set to {channel.mention}."
    )


@bot.tree.command(name="setwelcome", description="Choose the welcome channel")
@app_commands.checks.has_permissions(manage_guild=True)
async def setwelcome(interaction: discord.Interaction, channel: discord.TextChannel):
    set_setting(interaction.guild.id, "welcome", channel.id)
    await interaction.response.send_message(
        f"✅ Welcome channel set to {channel.mention}."
    )


@bot.tree.command(name="config", description="Show server bot settings")
async def config(interaction: discord.Interaction):
    logs = get_setting(interaction.guild.id, "logs")
    welcome = get_setting(interaction.guild.id, "welcome")

    await interaction.response.send_message(
        f"🌌 **Teensaturn's Bot Settings**\n"
        f"Logs: {f'<#{logs}>' if logs else 'Not set'}\n"
        f"Welcome: {f'<#{welcome}>' if welcome else 'Not set'}"
    )


@bot.tree.command(name="slowmode", description="Set channel slowmode")
@app_commands.checks.has_permissions(manage_channels=True)
async def slowmode(interaction: discord.Interaction,
                   seconds: app_commands.Range[int, 0, 21600]):
    await interaction.channel.edit(slowmode_delay=seconds)
    await interaction.response.send_message(
        f"🐢 Slowmode set to {seconds} seconds."
    )


# ---------------- FUN & INFO ----------------

@bot.tree.command(name="8ball", description="Ask the magic 8-ball")
async def eightball(interaction: discord.Interaction, question: str):
    answers = [
        "Yes!", "No!", "Definitely!", "Probably not.",
        "Ask again later.", "Absolutely!", "I don't think so."
    ]
    await interaction.response.send_message(
        f"🎱 **{question}**\n{random.choice(answers)}"
    )


@bot.tree.command(name="coinflip", description="Flip a coin")
async def coinflip(interaction: discord.Interaction):
    await interaction.response.send_message(
        f"🪙 {random.choice(['Heads', 'Tails'])}!"
    )


@bot.tree.command(name="poll", description="Create a yes/no poll")
async def poll(interaction: discord.Interaction, question: str):
    await interaction.response.defer(ephemeral=True)
    message = await interaction.channel.send(
        f"📊 **{question}**\n👍 Yes\n👎 No"
    )
    await message.add_reaction("👍")
    await message.add_reaction("👎")
    await interaction.followup.send("✅ Poll created!")


@bot.tree.command(name="avatar", description="Show a member's avatar")
async def avatar(interaction: discord.Interaction,
                 member: discord.Member = None):
    member = member or interaction.user
    embed = discord.Embed(title=f"{member.display_name}'s Avatar")
    embed.set_image(url=member.display_avatar.url)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="userinfo", description="Show member information")
async def userinfo(interaction: discord.Interaction,
                   member: discord.Member = None):
    member = member or interaction.user
    embed = discord.Embed(title=f"👤 {member}")
    embed.add_field(name="User ID", value=member.id)
    embed.add_field(
        name="Account created",
        value=member.created_at.strftime("%d %b %Y")
    )
    embed.add_field(
        name="Joined server",
        value=member.joined_at.strftime("%d %b %Y")
        if member.joined_at else "Unknown"
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="serverinfo", description="Show server information")
async def serverinfo(interaction: discord.Interaction):
    guild = interaction.guild
    embed = discord.Embed(title=f"🌌 {guild.name}")
    embed.add_field(name="Members", value=guild.member_count)
    embed.add_field(name="Channels", value=len(guild.channels))
    embed.add_field(name="Roles", value=len(guild.roles))
    if guild.icon:
        embed.set_thumbnail(url=guild.icon.url)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="ping", description="Check bot latency")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(
        f"🏓 Pong! {round(bot.latency * 1000)}ms"
    )


@bot.tree.command(name="help", description="Show all bot commands")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🌌 Teensaturn's Bot",
        description="Available slash commands"
    )
    embed.add_field(
        name="Moderation",
        value="/ban /kick /timeout /untimeout /warn /warnings "
              "/clearwarnings /clear",
        inline=False
    )
    embed.add_field(
        name="Roles",
        value="/addrole /removerole /createrole /deleterole",
        inline=False
    )
    embed.add_field(
        name="Server",
        value="/lock /unlock /slowmode /setlogs /setwelcome /config",
        inline=False
    )
    embed.add_field(
        name="Fun & Info",
        value="/8ball /coinflip /poll /avatar /userinfo "
              "/serverinfo /ping /help",
        inline=False
    )
    embed.add_field(
        name="Economy",
        value="/balance /daily /work /leaderboard",
        inline=False
    )
    await interaction.response.send_message(embed=embed)


# ---------------- ECONOMY ----------------

@bot.tree.command(name="balance", description="Check your coin balance")
async def balance(interaction: discord.Interaction):
    coins = get_balance(interaction.guild.id, interaction.user.id)
    await interaction.response.send_message(f"💰 You have **{coins} coins**.")


@bot.tree.command(name="daily", description="Claim daily coins")
async def daily(interaction: discord.Interaction):
    guild_id = interaction.guild.id
    user_id = interaction.user.id
    today = datetime.now(timezone.utc).date().isoformat()

    row = db.execute(
        "SELECT last_daily FROM balances WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone()

    if row and row[0] == today:
        return await interaction.response.send_message(
            "⏰ You've already claimed your daily coins!"
        )

    add_coins(guild_id, user_id, 100)
    db.execute(
        "UPDATE balances SET last_daily=? WHERE guild_id=? AND user_id=?",
        (today, guild_id, user_id)
    )
    db.commit()

    await interaction.response.send_message("🎁 You received **100 coins**!")


@bot.tree.command(name="work", description="Work to earn coins")
async def work(interaction: discord.Interaction):
    amount = random.randint(20, 100)
    add_coins(interaction.guild.id, interaction.user.id, amount)
    await interaction.response.send_message(
        f"💼 You earned **{amount} coins**!"
    )


@bot.tree.command(name="leaderboard", description="Top 10 richest members")
async def leaderboard(interaction: discord.Interaction):
    rows = db.execute(
        "SELECT user_id, coins FROM balances WHERE guild_id=? "
        "ORDER BY coins DESC LIMIT 10",
        (interaction.guild.id,)
    ).fetchall()

    if not rows:
        return await interaction.response.send_message(
            "No one has earned coins yet!"
        )

    lines = [
        f"**{i}.** <@{user_id}> — {coins} coins"
        for i, (user_id, coins) in enumerate(rows, start=1)
    ]
    await interaction.response.send_message(
        "🏆 **Coin Leaderboard**\n" + "\n".join(lines)
    )


# ---------------- ERROR HANDLING ----------------

@bot.tree.error
async def command_error(interaction: discord.Interaction,
                        error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        message = "❌ You don't have permission to use this command."
    elif isinstance(error, app_commands.BotMissingPermissions):
        message = "❌ I don't have the permissions needed."
    else:
        print("Command error:", repr(error))
        message = "❌ Something went wrong. Check the Render logs."

    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


# ---------------- RENDER WEB SERVER ----------------

async def health_check(request):
    return web.Response(text="Teensaturn's Bot is online! 🌌")


async def main():
    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)

    runner = web.AppRunner(app)
    await runner.setup()

    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    print(f"Web server running on port {PORT}")

    try:
        await bot.start(TOKEN)
    finally:
        await runner.cleanup()
        db.close()


asyncio.run(main())
