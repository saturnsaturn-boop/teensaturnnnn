
import os
import random
import sqlite3
import discord
from discord import app_commands
from discord.ext import commands
from datetime import timedelta, datetime, timezone

TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = os.getenv("DATABASE_PATH", "teensaturn.sqlite3")

intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.guilds = True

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
    last_daily TEXT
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

locked_channels = {}


def setting(guild_id, name):
    row = db.execute(
        "SELECT value FROM settings WHERE guild_id=? AND name=?",
        (guild_id, name)
    ).fetchone()
    return row[0] if row else None


def set_setting(guild_id, name, value):
    db.execute(
        "INSERT OR REPLACE INTO settings VALUES (?, ?, ?)",
        (guild_id, name, str(value))
    )
    db.commit()


def get_balance(guild_id, user_id):
    row = db.execute(
        "SELECT coins FROM balances WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone()
    return row[0] if row else 0


def add_coins(guild_id, user_id, amount):
    current = get_balance(guild_id, user_id)
    db.execute(
        "INSERT OR REPLACE INTO balances "
        "(guild_id, user_id, coins, last_daily) VALUES (?, ?, ?, "
        "COALESCE((SELECT last_daily FROM balances "
        "WHERE guild_id=? AND user_id=?), NULL))",
        (guild_id, user_id, current + amount, guild_id, user_id)
    )
    db.commit()


async def log_action(guild, message):
    channel_id = setting(guild.id, "logs")
    if channel_id:
        channel = guild.get_channel(int(channel_id))
        if channel:
            try:
                await channel.send(message)
            except discord.Forbidden:
                pass


@bot.event
async def on_ready():
    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} commands.")
    except Exception as error:
        print("Command sync error:", error)

    print(f"Logged in as {bot.user}")


@bot.event
async def on_member_join(member):
    channel_id = setting(member.guild.id, "welcome")
    if channel_id:
        channel = member.guild.get_channel(int(channel_id))
        if channel:
            await channel.send(
                f"Welcome {member.mention} to **{member.guild.name}**!"
            )

    await log_action(
        member.guild,
        f"📥 {member} joined the server."
    )


@bot.event
async def on_member_remove(member):
    await log_action(
        member.guild,
        f"📤 {member} left the server."
    )


@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return

    # Simple repeated-message spam protection
    now = datetime.now(timezone.utc).timestamp()
    user_id = message.author.id
    previous = getattr(bot, "spam_messages", {})
    bot.spam_messages = previous

    history = previous.get(user_id, [])
    history = [t for t in history if now - t < 5]
    history.append(now)
    previous[user_id] = history

    if len(history) >= 7:
        try:
            await message.author.timeout(
                timedelta(minutes=1),
                reason="Automatic spam protection"
            )
            await message.channel.send(
                f"{message.author.mention} was timed out for spamming."
            )
            await log_action(
                message.guild,
                f"🚫 {message.author} was timed out for spam."
            )
        except discord.Forbidden:
            pass
        previous[user_id] = []

    await bot.process_commands(message)


# ---------------- MODERATION ----------------

@bot.tree.command(name="ban", description="Ban a member")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction: discord.Interaction,
              member: discord.Member, reason: str = "No reason provided"):
    await member.ban(reason=reason)
    await interaction.response.send_message(
        f"🔨 {member} was banned. Reason: {reason}"
    )
    await log_action(interaction.guild, f"🔨 {member} was banned: {reason}")


@bot.tree.command(name="kick", description="Kick a member")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(interaction: discord.Interaction,
               member: discord.Member, reason: str = "No reason provided"):
    await member.kick(reason=reason)
    await interaction.response.send_message(
        f"👢 {member} was kicked. Reason: {reason}"
    )
    await log_action(interaction.guild, f"👢 {member} was kicked: {reason}")


@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout(interaction: discord.Interaction,
                  member: discord.Member, minutes: app_commands.Range[int, 1, 40320],
                  reason: str = "No reason provided"):
    await member.timeout(timedelta(minutes=minutes), reason=reason)
    await interaction.response.send_message(
        f"⏱️ {member} was timed out for {minutes} minutes."
    )
    await log_action(
        interaction.guild,
        f"⏱️ {member} timed out for {minutes} minutes: {reason}"
    )


@bot.tree.command(name="untimeout", description="Remove a member's timeout")
@app_commands.checks.has_permissions(moderate_members=True)
async def untimeout(interaction: discord.Interaction, member: discord.Member):
    await member.timeout(None)
    await interaction.response.send_message(
        f"✅ Timeout removed for {member}."
    )


@bot.tree.command(name="warn", description="Warn a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def warn(interaction: discord.Interaction,
               member: discord.Member, reason: str = "No reason provided"):
    db.execute(
        "INSERT INTO warnings VALUES (?, ?, ?, ?)",
        (interaction.guild.id, member.id, interaction.user.id, reason)
    )
    db.commit()

    await interaction.response.send_message(
        f"⚠️ {member.mention} has been warned. Reason: {reason}"
    )
    await log_action(interaction.guild, f"⚠️ {member} warned: {reason}")


@bot.tree.command(name="warnings", description="View a member's warnings")
@app_commands.checks.has_permissions(moderate_members=True)
async def warnings(interaction: discord.Interaction, member: discord.Member):
    rows = db.execute(
        "SELECT reason FROM warnings WHERE guild_id=? AND user_id=?",
        (interaction.guild.id, member.id)
    ).fetchall()

    if not rows:
        return await interaction.response.send_message(
            "✅ This member has no warnings."
        )

    result = "\n".join(
        f"{i + 1}. {row[0]}" for i, row in enumerate(rows)
    )
    await interaction.response.send_message(
        f"Warnings for {member.mention}:\n{result}"
    )


@bot.tree.command(name="clearwarnings", description="Clear a member's warnings")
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
    await interaction.followup.send(
        f"🧹 Deleted {len(deleted)} messages."
    )


# ---------------- LOCK / UNLOCK ----------------

@bot.tree.command(name="lock", description="Lock every channel in the server")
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
            await channel.set_permissions(
                everyone,
                overwrite=overwrite,
                reason=f"Server locked by {interaction.user}"
            )
            count += 1
        except (discord.Forbidden, discord.HTTPException):
            continue

    await interaction.followup.send(
        f"🔒 Locked {count} channels for @everyone. "
        "Existing role-specific permissions may still allow access."
    )
    await log_action(guild, f"🔒 Server locked by {interaction.user}.")


@bot.tree.command(name="unlock", description="Unlock every channel in the server")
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
            await channel.set_permissions(
                everyone,
                overwrite=overwrite,
                reason=f"Server unlocked by {interaction.user}"
            )
            count += 1
        except (discord.Forbidden, discord.HTTPException):
            continue

    await interaction.followup.send(
        f"🔓 Unlocked {count} channels. "
        "Original custom @everyone settings may need to be restored manually."
    )
    await log_action(guild, f"🔓 Server unlocked by {interaction.user}.")


# ---------------- ROLES ----------------

@bot.tree.command(name="addrole", description="Give a member a role")
@app_commands.checks.has_permissions(manage_roles=True)
async def addrole(interaction: discord.Interaction,
                  member: discord.Member, role: discord.Role):
    await member.add_roles(role)
    await interaction.response.send_message(
        f"✅ Added {role.mention} to {member.mention}."
    )


@bot.tree.command(name="removerole", description="Remove a member's role")
@app_commands.checks.has_permissions(manage_roles=True)
async def removerole(interaction: discord.Interaction,
                     member: discord.Member, role: discord.Role):
    await member.remove_roles(role)
    await interaction.response.send_message(
        f"✅ Removed {role.mention} from {member.mention}."
    )


@bot.tree.command(name="createrole", description="Create a role")
@app_commands.checks.has_permissions(manage_roles=True)
async def createrole(interaction: discord.Interaction, name: str):
    role = await interaction.guild.create_role(name=name)
    await interaction.response.send_message(
        f"✅ Created role **{role.name}**."
    )


@bot.tree.command(name="deleterole", description="Delete a role")
@app_commands.checks.has_permissions(manage_roles=True)
async def deleterole(interaction: discord.Interaction, role: discord.Role):
    name = role.name
    await role.delete()
    await interaction.response.send_message(
        f"🗑️ Deleted role **{name}**."
    )


# ---------------- SERVER SETTINGS ----------------

@bot.tree.command(name="setlogs", description="Set the logs channel")
@app_commands.checks.has_permissions(manage_guild=True)
async def setlogs(interaction: discord.Interaction,
                  channel: discord.TextChannel):
    set_setting(interaction.guild.id, "logs", channel.id)
    await interaction.response.send_message(
        f"✅ Logs channel set to {channel.mention}."
    )


@bot.tree.command(name="setwelcome", description="Set the welcome channel")
@app_commands.checks.has_permissions(manage_guild=True)
async def setwelcome(interaction: discord.Interaction,
                     channel: discord.TextChannel):
    set_setting(interaction.guild.id, "welcome", channel.id)
    await interaction.response.send_message(
        f"✅ Welcome channel set to {channel.mention}."
    )


@bot.tree.command(name="config", description="Show bot settings")
async def config(interaction: discord.Interaction):
    logs = setting(interaction.guild.id, "logs")
    welcome = setting(interaction.guild.id, "welcome")

    await interaction.response.send_message(
        f"**Teensaturn's Bot Settings**\n"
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


# ---------------- FUN COMMANDS ----------------

@bot.tree.command(name="8ball", description="Ask the magic 8-ball")
async def eightball(interaction: discord.Interaction, question: str):
    answers = [
        "Yes!", "No!", "Definitely!", "Probably not.",
        "Ask again later.", "Absolutely!", "I don't think so."
    ]
    await interaction.response.send_message(
        f"🎱 **Question:** {question}\n**Answer:** {random.choice(answers)}"
    )


@bot.tree.command(name="coinflip", description="Flip a coin")
async def coinflip(interaction: discord.Interaction):
    await interaction.response.send_message(
        f"🪙 {random.choice(['Heads', 'Tails'])}!"
    )


@bot.tree.command(name="poll", description="Create a yes or no poll")
async def poll(interaction: discord.Interaction, question: str):
    message = await interaction.channel.send(
        f"📊 **Poll:** {question}\n👍 Yes\n👎 No"
    )
    await message.add_reaction("👍")
    await message.add_reaction("👎")
    await interaction.response.send_message(
        "✅ Poll created!", ephemeral=True
    )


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
    embed.add_field(name="Joined", value=member.joined_at.strftime("%d %b %Y") if member.joined_at else "Unknown")
    embed.add_field(name="Created", value=member.created_at.strftime("%d %b %Y"))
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


@bot.tree.command(name="help", description="Show bot commands")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🌌 Teensaturn's Bot",
        description="Here are the available commands."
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
        value="/poll /coinflip /8ball /avatar /userinfo "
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

@bot.tree.command(name="balance", description="Check your coins")
async def balance(interaction: discord.Interaction):
    coins = get_balance(interaction.guild.id, interaction.user.id)
    await interaction.response.send_message(
        f"💰 You have **{coins}** coins."
    )


@bot.tree.command(name="daily", description="Claim your daily coins")
async def daily(interaction: discord.Interaction):
    guild_id = interaction.guild.id
    user_id = interaction.user.id

    row = db.execute(
        "SELECT last_daily FROM balances WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone()

    today = datetime.now(timezone.utc).date().isoformat()

    if row and row[0] == today:
        return await interaction.response.send_message(
            "⏰ You already claimed your daily coins!"
        )

    add_coins(guild_id, user_id, 100)

    db.execute(
        "UPDATE balances SET last_daily=? WHERE guild_id=? AND user_id=?",
        (today, guild_id, user_id)
    )
    db.commit()

    await interaction.response.send_message(
        "🎁 You received **100 coins**!"
    )


@bot.tree.command(name="work", description="Work to earn coins")
async def work(interaction: discord.Interaction):
    amount = random.randint(20, 100)
    add_coins(interaction.guild.id, interaction.user.id, amount)
    await interaction.response.send_message(
        f"💼 You worked and earned **{amount} coins**!"
    )


@bot.tree.command(name="leaderboard", description="Show the richest members")
async def leaderboard(interaction: discord.Interaction):
    rows = db.execute(
        "SELECT user_id, coins FROM balances "
        "WHERE guild_id=? ORDER BY coins DESC LIMIT 10",
        (interaction.guild.id,)
    ).fetchall()

    if not rows:
        return await interaction.response.send_message(
            "No one has earned coins yet!"
        )

    lines = []
    for index, (user_id, coins) in enumerate(rows, start=1):
        lines.append(f"**{index}.** <@{user_id}> — {coins} coins")

    await interaction.response.send_message(
        "🏆 **Coin Leaderboard**\n" + "\n".join(lines)
    )


# ---------------- ERROR HANDLING ----------------

@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError
):
    if isinstance(error, app_commands.MissingPermissions):
        message = "❌ You don't have permission to use this command."
    elif isinstance(error, app_commands.BotMissingPermissions):
        message = "❌ I don't have the permissions needed for this command."
    else:
        print("Command error:", repr(error))
        message = "❌ Something went wrong while running that command."

    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


if not TOKEN:
    raise RuntimeError("Set the DISCORD_TOKEN environment variable.")

bot.run(TOKEN)
