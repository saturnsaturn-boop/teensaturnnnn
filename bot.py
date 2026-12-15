
import os
import random
import re
import aiohttp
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
db.execute("""
CREATE TABLE IF NOT EXISTS role_panels (
    message_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS role_panel_items (
    message_id INTEGER NOT NULL,
    role_id INTEGER NOT NULL,
    label TEXT NOT NULL,
    emoji TEXT,
    PRIMARY KEY (message_id, role_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS reaction_roles (
    message_id INTEGER NOT NULL,
    guild_id INTEGER NOT NULL,
    emoji_id INTEGER NOT NULL,
    role_id INTEGER NOT NULL,
    PRIMARY KEY (message_id, emoji_id)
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


def get_role_panel_items(message_id):
    return db.execute(
        "SELECT role_id, label, emoji FROM role_panel_items "
        "WHERE message_id=? ORDER BY rowid",
        (message_id,)
    ).fetchall()


def build_role_panel_embed(title, description, items):
    embed = discord.Embed(
        title=title,
        description=description or "Press a button below to get or remove a role.",
        color=discord.Color.from_rgb(150, 120, 190)
    )
    if items:
        lines = []
        for role_id, label, emoji in items:
            prefix = f"{emoji} " if emoji else ""
            lines.append(f"{prefix}**{label}** — <@&{role_id}>")
        embed.add_field(name="Available roles", value="\\n".join(lines), inline=False)
    embed.set_footer(text="Press a role button to toggle that role.")
    return embed


class RoleToggleButton(discord.ui.Button):
    def __init__(self, panel_id, role_id, label, emoji=None):
        super().__init__(
            label=label[:80],
            emoji=emoji or None,
            style=discord.ButtonStyle.secondary,
            custom_id=f"rolepanel:{panel_id}:{role_id}"
        )
        self.panel_id = panel_id
        self.role_id = role_id

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message(
                "This role panel can only be used inside its server.", ephemeral=True
            )

        role = interaction.guild.get_role(self.role_id)
        if role is None:
            return await interaction.response.send_message(
                "That role no longer exists. Ask a moderator to update this panel.",
                ephemeral=True
            )

        bot_member = interaction.guild.me
        if not bot_member or not role.is_assignable():
            return await interaction.response.send_message(
                "I cannot manage that role. Move my bot role above it in Server Settings → Roles.",
                ephemeral=True
            )

        try:
            if role in interaction.user.roles:
                await interaction.user.remove_roles(role, reason="Self-service role panel")
                message = f"Removed {role.mention}."
            else:
                await interaction.user.add_roles(role, reason="Self-service role panel")
                message = f"Added {role.mention}."
            await interaction.response.send_message(message, ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message(
                "I do not have permission to manage that role.", ephemeral=True
            )
        except discord.HTTPException:
            await interaction.response.send_message(
                "Discord could not update your role. Please try again.", ephemeral=True
            )


class RolePanelView(discord.ui.View):
    def __init__(self, panel_id, items):
        super().__init__(timeout=None)
        for role_id, label, emoji in items[:25]:
            self.add_item(RoleToggleButton(panel_id, role_id, label, emoji))


def make_role_panel_view(message_id):
    return RolePanelView(message_id, get_role_panel_items(message_id))


async def refresh_role_panel(bot, message_id):
    panel = db.execute(
        "SELECT channel_id, title, description FROM role_panels WHERE message_id=?",
        (message_id,)
    ).fetchone()
    if not panel:
        return False
    channel = bot.get_channel(panel[0])
    if channel is None:
        try:
            channel = await bot.fetch_channel(panel[0])
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return False
    try:
        message = await channel.fetch_message(message_id)
        items = get_role_panel_items(message_id)
        await message.edit(
            embed=build_role_panel_embed(panel[1], panel[2], items),
            view=RolePanelView(message_id, items)
        )
        return True
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return False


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


# ---------------- REACTION ROLES ----------------

REACTION_ROLE_OPTIONS = [
    (1582330247557419028, 1542812320646959214, "Role 1"),
    (1582330914661208145, 1541191912730398780, "Role 2"),
    (1582338583530840175, 1407875196517351545, "Role 3"),
    (1582338380782370877, 661488929303822337, "Role 4"),
]


async def update_reaction_role(payload: discord.RawReactionActionEvent, add: bool):
    if payload.guild_id is None or payload.user_id == bot.user.id:
        return

    emoji_id = payload.emoji.id
    if emoji_id is None:
        return

    row = db.execute(
        "SELECT role_id FROM reaction_roles WHERE message_id=? AND emoji_id=? AND guild_id=?",
        (payload.message_id, emoji_id, payload.guild_id)
    ).fetchone()
    if not row:
        return

    guild = bot.get_guild(payload.guild_id)
    if guild is None:
        return

    role = guild.get_role(row[0])
    if role is None or not role.is_assignable():
        return

    member = guild.get_member(payload.user_id)
    if member is None:
        try:
            member = await guild.fetch_member(payload.user_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return

    try:
        if add and role not in member.roles:
            await member.add_roles(role, reason="Reaction role")
        elif not add and role in member.roles:
            await member.remove_roles(role, reason="Reaction role removed")
    except (discord.Forbidden, discord.HTTPException) as error:
        print(f"Reaction role update failed for {member.id}: {error}")


@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    await update_reaction_role(payload, add=True)


@bot.event
async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent):
    await update_reaction_role(payload, add=False)


# ---------------- STARTUP ----------------

_role_views_registered = False


@bot.event
async def on_ready():
    global _role_views_registered
    if not _role_views_registered:
        for (message_id,) in db.execute("SELECT message_id FROM role_panels").fetchall():
            bot.add_view(make_role_panel_view(message_id), message_id=message_id)
        _role_views_registered = True

    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as error:
        print("Sync error:", error)

    print(f"🌌 {bot.user} is online!")


@bot.event
async def on_member_join(member):
    auto_role_id = get_setting(member.guild.id, "autorole")
    if auto_role_id:
        role = member.guild.get_role(int(auto_role_id))
        if role and role.is_assignable():
            try:
                await member.add_roles(role, reason="Configured automatic join role")
            except discord.HTTPException:
                pass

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

@bot.tree.command(name="get_role", description="Post the four reaction roles in a chosen channel")
@app_commands.checks.has_permissions(manage_roles=True)
async def get_role(interaction: discord.Interaction, channel: discord.TextChannel):
    if interaction.guild is None:
        return await interaction.response.send_message(
            "This command can only be used in a server.", ephemeral=True
        )

    await interaction.response.defer(ephemeral=True)
    embed = discord.Embed(
        title="Choose your roles",
        description=(
            "React below to receive the matching role. Remove your reaction "
            "to remove that role.\n\n"
            "1️⃣ — Role 1\n2️⃣ — Role 2\n3️⃣ — Role 3\n4️⃣ — Role 4"
        ),
        color=discord.Color.from_rgb(150, 120, 190)
    )
    embed.set_footer(text="React again any time to update your roles.")

    try:
        message = await channel.send(embed=embed)
        for index, (role_id, emoji_id, label) in enumerate(REACTION_ROLE_OPTIONS, start=1):
            role = interaction.guild.get_role(role_id)
            if role is None:
                await message.delete()
                return await interaction.followup.send(
                    f"I couldn't find {label} (ID: {role_id}) in this server.",
                    ephemeral=True
                )
            if not role.is_assignable():
                await message.delete()
                return await interaction.followup.send(
                    f"I can't assign {role.mention}. Move the bot's role above it "
                    "in Server Settings → Roles.", ephemeral=True
                )

            # Discord resolves the custom emoji by ID; the placeholder name is only
            # used to form the emoji identifier sent to Discord.
            emoji = discord.PartialEmoji(name=f"role{index}", id=emoji_id)
            await message.add_reaction(emoji)
            db.execute(
                "INSERT OR REPLACE INTO reaction_roles (message_id, guild_id, emoji_id, role_id) "
                "VALUES (?, ?, ?, ?)",
                (message.id, interaction.guild.id, emoji_id, role_id)
            )
        db.commit()
        await interaction.followup.send(
            f"Reaction-role embed posted in {channel.mention}.", ephemeral=True
        )
    except discord.Forbidden:
        await interaction.followup.send(
            "I need View Channel, Send Messages, Embed Links, Add Reactions, "
            "Manage Roles, and permission to manage the four roles.", ephemeral=True
        )
    except discord.HTTPException as error:
        print("Could not create reaction-role embed:", repr(error))
        await interaction.followup.send(
            "Discord couldn't create the reaction-role embed. Check that all four "
            "custom emojis are available to the bot and try again.", ephemeral=True
        )


@bot.tree.command(name="steal_emoji", description="Copy a custom emoji into this server")
@app_commands.checks.has_permissions(manage_emojis_and_stickers=True)
async def steal_emoji(
    interaction: discord.Interaction,
    emoji: str,
    name: str | None = None
):
    if interaction.guild is None:
        return await interaction.response.send_message(
            "This command can only be used in a server.", ephemeral=True
        )

    source = discord.PartialEmoji.from_str(emoji.strip())
    if source.id is None:
        return await interaction.response.send_message(
            "Paste a custom emoji such as `<:name:123456789>` or `<a:name:123456789>`. "
            "Unicode emojis can't be imported as custom server emojis.",
            ephemeral=True
        )

    await interaction.response.defer(ephemeral=True, thinking=True)
    emoji_name = (name or source.name or "imported_emoji").lower()
    emoji_name = re.sub(r"[^a-z0-9_]", "_", emoji_name)[:32].strip("_") or "imported_emoji"

    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(str(source.url)) as response:
                if response.status != 200:
                    return await interaction.followup.send(
                        f"I couldn't download that emoji (HTTP {response.status}). "
                        "Make sure the emoji is still available.", ephemeral=True
                    )
                image_bytes = await response.read()

        created = await interaction.guild.create_custom_emoji(
            name=emoji_name, image=image_bytes, reason=f"Emoji imported by {interaction.user}"
        )
        await interaction.followup.send(
            f"Successfully added {created} to this server!\nName: `{created.name}`\nID: `{created.id}`",
            ephemeral=True
        )
    except discord.Forbidden:
        await interaction.followup.send(
            "I need the **Manage Expressions** permission to add emojis to this server.",
            ephemeral=True
        )
    except discord.HTTPException as error:
        print("Emoji import failed:", repr(error))
        await interaction.followup.send(
            "Discord rejected that emoji. It may be too large, unavailable, or "
            "your server may have reached its emoji limit.", ephemeral=True
        )
    except aiohttp.ClientError as error:
        print("Emoji download failed:", repr(error))
        await interaction.followup.send(
            "I couldn't download that emoji from Discord's CDN.", ephemeral=True
        )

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


@bot.tree.command(name="autorole_set", description="Set the role automatically given to new members")
@app_commands.checks.has_permissions(manage_roles=True)
async def autorole_set(interaction: discord.Interaction, role: discord.Role):
    if not role.is_assignable():
        return await interaction.response.send_message(
            "I cannot assign that role. Put my bot role above it.", ephemeral=True
        )
    set_setting(interaction.guild.id, "autorole", role.id)
    await interaction.response.send_message(
        f"New members will automatically receive {role.mention}."
    )


@bot.tree.command(name="autorole_remove", description="Disable the automatic join role")
@app_commands.checks.has_permissions(manage_roles=True)
async def autorole_remove(interaction: discord.Interaction):
    db.execute(
        "DELETE FROM settings WHERE guild_id=? AND name='autorole'",
        (interaction.guild.id,)
    )
    db.commit()
    await interaction.response.send_message("Automatic join role disabled.")


@bot.tree.command(name="autorole", description="Show the current automatic join role")
async def autorole(interaction: discord.Interaction):
    role_id = get_setting(interaction.guild.id, "autorole")
    role = interaction.guild.get_role(int(role_id)) if role_id else None
    await interaction.response.send_message(
        f"Automatic join role: {role.mention if role else 'Not configured'}",
        ephemeral=True
    )


@bot.tree.command(name="role_update", description="Update a role's name, colour and display settings")
@app_commands.checks.has_permissions(manage_roles=True)
async def role_update(
    interaction: discord.Interaction,
    role: discord.Role,
    name: str = None,
    color: str = None,
    hoist: bool = None,
    mentionable: bool = None
):
    if not role.is_assignable():
        return await interaction.response.send_message(
            "I cannot edit that role. Check the bot's role hierarchy.", ephemeral=True
        )
    if name is None and color is None and hoist is None and mentionable is None:
        return await interaction.response.send_message(
            "Provide at least one setting to update.", ephemeral=True
        )

    kwargs = {}
    if name is not None:
        kwargs["name"] = name[:100]
    if color is not None:
        try:
            clean = color.strip().replace("#", "")
            if len(clean) not in (3, 6):
                raise ValueError
            kwargs["colour"] = discord.Colour(int(clean, 16))
        except ValueError:
            return await interaction.response.send_message(
                "Colour must be a hex value such as `#B7825F`.", ephemeral=True
            )
    if hoist is not None:
        kwargs["hoist"] = hoist
    if mentionable is not None:
        kwargs["mentionable"] = mentionable

    try:
        await role.edit(reason=f"Updated by {interaction.user}", **kwargs)
        await interaction.response.send_message(f"Updated {role.mention}.")
    except discord.Forbidden:
        await interaction.response.send_message(
            "I do not have permission to edit that role.", ephemeral=True
        )


@bot.tree.command(name="role_info", description="Show details about a role")
async def role_info(interaction: discord.Interaction, role: discord.Role):
    embed = discord.Embed(title=f"Role: {role.name}", color=role.color)
    embed.add_field(name="ID", value=str(role.id))
    embed.add_field(name="Members", value=str(len(role.members)))
    embed.add_field(name="Colour", value=str(role.color))
    embed.add_field(name="Hoisted", value=str(role.hoist))
    embed.add_field(name="Mentionable", value=str(role.mentionable))
    embed.add_field(name="Position", value=str(role.position))
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="role_members", description="List members who have a role")
@app_commands.checks.has_permissions(manage_roles=True)
async def role_members(interaction: discord.Interaction, role: discord.Role):
    members = role.members
    if not members:
        return await interaction.response.send_message(
            f"No cached members currently have {role.mention}.", ephemeral=True
        )
    lines = [member.mention for member in members[:40]]
    suffix = f"\\n…and {len(members) - 40} more." if len(members) > 40 else ""
    embed = discord.Embed(
        title=f"Members with {role.name}",
        description="\\n".join(lines) + suffix,
        color=role.color
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="rolepanel_create", description="Create an embed with self-service role buttons")
@app_commands.checks.has_permissions(manage_roles=True)
async def rolepanel_create(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    title: str,
    description: str
):
    if not channel.permissions_for(interaction.guild.me).send_messages:
        return await interaction.response.send_message(
            "I cannot send messages in that channel.", ephemeral=True
        )
    embed = build_role_panel_embed(title[:256], description[:4000], [])
    message = await channel.send(embed=embed)
    db.execute(
        "INSERT INTO role_panels VALUES (?, ?, ?, ?, ?)",
        (message.id, interaction.guild.id, channel.id, title[:256], description[:4000])
    )
    db.commit()
    bot.add_view(RolePanelView(message.id, []), message_id=message.id)
    await interaction.response.send_message(
        f"Role panel created in {channel.mention}. Message ID: `{message.id}`. "
        "Use `/rolepanel_add` to add buttons.",
        ephemeral=True
    )


@bot.tree.command(name="rolepanel_add", description="Add a role button to an embed role panel")
@app_commands.checks.has_permissions(manage_roles=True)
async def rolepanel_add(
    interaction: discord.Interaction,
    message_id: str,
    role: discord.Role,
    label: str,
    emoji: str = None
):
    try:
        panel_id = int(message_id)
    except ValueError:
        return await interaction.response.send_message("Message ID must be a number.", ephemeral=True)

    panel = db.execute(
        "SELECT guild_id FROM role_panels WHERE message_id=?", (panel_id,)
    ).fetchone()
    if not panel or panel[0] != interaction.guild.id:
        return await interaction.response.send_message(
            "I could not find that role panel in this server.", ephemeral=True
        )
    if not role.is_assignable():
        return await interaction.response.send_message(
            "I cannot assign that role. Move my bot role above it.", ephemeral=True
        )
    if len(get_role_panel_items(panel_id)) >= 25:
        return await interaction.response.send_message(
            "A Discord message can have at most 25 role buttons.", ephemeral=True
        )
    db.execute(
        "INSERT OR REPLACE INTO role_panel_items VALUES (?, ?, ?, ?)",
        (panel_id, role.id, label[:80], emoji[:100] if emoji else None)
    )
    db.commit()
    if await refresh_role_panel(bot, panel_id):
        await interaction.response.send_message(
            f"Added the {label} button for {role.mention}.", ephemeral=True
        )
    else:
        await interaction.response.send_message(
            "The panel was saved, but I could not edit its message. Check the channel permissions.",
            ephemeral=True
        )


@bot.tree.command(name="rolepanel_remove", description="Remove a role button from a panel")
@app_commands.checks.has_permissions(manage_roles=True)
async def rolepanel_remove(
    interaction: discord.Interaction,
    message_id: str,
    role: discord.Role
):
    try:
        panel_id = int(message_id)
    except ValueError:
        return await interaction.response.send_message("Message ID must be a number.", ephemeral=True)
    panel = db.execute(
        "SELECT guild_id FROM role_panels WHERE message_id=?", (panel_id,)
    ).fetchone()
    if not panel or panel[0] != interaction.guild.id:
        return await interaction.response.send_message("Role panel not found.", ephemeral=True)
    db.execute(
        "DELETE FROM role_panel_items WHERE message_id=? AND role_id=?",
        (panel_id, role.id)
    )
    db.commit()
    if await refresh_role_panel(bot, panel_id):
        await interaction.response.send_message("Role button removed.", ephemeral=True)
    else:
        await interaction.response.send_message(
            "I could not update that panel message.", ephemeral=True
        )


@bot.tree.command(name="rolepanel_delete", description="Delete a role panel and its saved settings")
@app_commands.checks.has_permissions(manage_roles=True)
async def rolepanel_delete(interaction: discord.Interaction, message_id: str):
    try:
        panel_id = int(message_id)
    except ValueError:
        return await interaction.response.send_message("Message ID must be a number.", ephemeral=True)
    panel = db.execute(
        "SELECT guild_id, channel_id FROM role_panels WHERE message_id=?", (panel_id,)
    ).fetchone()
    if not panel or panel[0] != interaction.guild.id:
        return await interaction.response.send_message("Role panel not found.", ephemeral=True)
    channel = interaction.guild.get_channel(panel[1])
    if channel:
        try:
            message = await channel.fetch_message(panel_id)
            await message.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass
    db.execute("DELETE FROM role_panel_items WHERE message_id=?", (panel_id,))
    db.execute("DELETE FROM role_panels WHERE message_id=?", (panel_id,))
    db.commit()
    await interaction.response.send_message("Role panel deleted.", ephemeral=True)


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


@bot.tree.command(name="help", description="Show the complete command directory")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🌌 Teensaturn Bot — Command Directory",
        description="Use the slash commands below. Commands requiring permissions are marked by their category.",
        color=discord.Color.from_rgb(150, 120, 190)
    )
    embed.add_field(
        name="🛡️ Moderation",
        value="`/ban` `/kick` `/timeout` `/untimeout` `/warn` `/warnings` `/clearwarnings` `/clear`",
        inline=False
    )
    embed.add_field(
        name="🎭 Roles",
        value="`/get_role` `/steal_emoji` `/addrole` `/removerole` `/createrole` `/deleterole` `/autorole_set` `/autorole_remove` `/autorole` `/role_update` `/role_info` `/role_members`",
        inline=False
    )
    embed.add_field(
        name="🎛️ Self-Role Panels",
        value="`/rolepanel_create` `/rolepanel_add` `/rolepanel_remove` `/rolepanel_delete`",
        inline=False
    )
    embed.add_field(
        name="🧩 Embed Builder",
        value="`/embed_send` `/embed_edit` `/embed_delete` `/embed_announcement` `/embed_welcome` `/embed_rules` `/embed_staff` `/embed_links` `/embed_faq`",
        inline=False
    )
    embed.add_field(
        name="📌 Embed Templates",
        value="`/embed_event` `/embed_giveaway` `/embed_poll` `/embed_suggestion` `/embed_serverinfo` `/embed_userinfo` `/embed_roleinfo`",
        inline=False
    )
    embed.add_field(
        name="⚙️ Server",
        value="`/lock` `/unlock` `/slowmode` `/setlogs` `/setwelcome` `/config`",
        inline=False
    )
    embed.add_field(
        name="🎉 Fun & Information",
        value="`/8ball` `/coinflip` `/poll` `/avatar` `/userinfo` `/serverinfo` `/ping`",
        inline=False
    )
    embed.add_field(
        name="💰 Economy",
        value="`/balance` `/daily` `/work` `/leaderboard`",
        inline=False
    )
    embed.set_footer(text="Some commands require server permissions. Bot role must be above managed roles.")
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ---------------- EMBED COMMANDS ----------------

def parse_embed_colour(value: str | None, fallback=discord.Color.from_rgb(150, 120, 190)):
    if not value:
        return fallback
    value = value.strip().lstrip("#")
    if len(value) != 6 or not re.fullmatch(r"[0-9a-fA-F]{6}", value):
        raise ValueError("Colour must be a 6-digit hex value, for example #B7825F.")
    return discord.Color(int(value, 16))


async def post_embed(interaction, embed, channel=None):
    channel = channel or interaction.channel
    if not isinstance(channel, (discord.TextChannel, discord.Thread)):
        return await interaction.response.send_message(
            "Choose a text channel.", ephemeral=True
        )
    try:
        await channel.send(embed=embed)
        await interaction.response.send_message(
            f"Embed posted in {channel.mention}.", ephemeral=True
        )
    except discord.Forbidden:
        await interaction.response.send_message(
            "I need permission to view the channel, send messages and embed links there.",
            ephemeral=True
        )


@bot.tree.command(name="embed_send", description="Build and send a custom embed")
@app_commands.checks.has_permissions(manage_messages=True)
@app_commands.describe(
    title="Embed title",
    description="Main embed text",
    color="Hex colour, such as #B7825F",
    footer="Optional footer text",
    channel="Channel to post in (defaults to this channel)"
)
async def embed_send(
    interaction: discord.Interaction,
    title: str,
    description: str,
    color: str = "#9678BE",
    footer: str = None,
    channel: discord.TextChannel = None
):
    try:
        embed = discord.Embed(
            title=title[:256],
            description=description[:4000],
            color=parse_embed_colour(color)
        )
    except ValueError as error:
        return await interaction.response.send_message(str(error), ephemeral=True)
    if footer:
        embed.set_footer(text=footer[:2048])
    await post_embed(interaction, embed, channel)


@bot.tree.command(name="embed_announcement", description="Post an announcement embed")
@app_commands.checks.has_permissions(manage_messages=True)
async def embed_announcement(
    interaction: discord.Interaction,
    title: str,
    message: str,
    channel: discord.TextChannel = None
):
    embed = discord.Embed(
        title=f"📢 {title[:240]}",
        description=message[:4000],
        color=discord.Color.from_rgb(183, 130, 95),
        timestamp=datetime.now(timezone.utc)
    )
    embed.set_footer(text=f"Announcement by {interaction.user.display_name}")
    await post_embed(interaction, embed, channel)


@bot.tree.command(name="embed_rules", description="Post a server rules embed")
@app_commands.checks.has_permissions(manage_guild=True)
async def embed_rules(
    interaction: discord.Interaction,
    rules: str,
    channel: discord.TextChannel = None
):
    embed = discord.Embed(
        title="Server Rules",
        description=rules[:4000],
        color=discord.Color.from_rgb(183, 130, 95)
    )
    embed.set_footer(text=f"{interaction.guild.name} • Please follow these rules")
    await post_embed(interaction, embed, channel)


@bot.tree.command(name="embed_welcome", description="Post a welcome information embed")
@app_commands.checks.has_permissions(manage_messages=True)
async def embed_welcome(
    interaction: discord.Interaction,
    title: str,
    message: str,
    channel: discord.TextChannel = None
):
    embed = discord.Embed(
        title=title[:256],
        description=message[:4000],
        color=discord.Color.from_rgb(150, 120, 190)
    )
    if interaction.guild.icon:
        embed.set_thumbnail(url=interaction.guild.icon.url)
    embed.set_footer(text=f"Welcome to {interaction.guild.name}")
    await post_embed(interaction, embed, channel)


@bot.tree.command(name="embed_event", description="Create an event information embed")
@app_commands.checks.has_permissions(manage_events=True)
async def embed_event(
    interaction: discord.Interaction,
    event_name: str,
    date_and_time: str,
    details: str,
    channel: discord.TextChannel = None
):
    embed = discord.Embed(
        title=f"📅 {event_name[:240]}",
        description=details[:3500],
        color=discord.Color.blue()
    )
    embed.add_field(name="Date & time", value=date_and_time[:1024], inline=False)
    embed.add_field(name="Hosted by", value=interaction.user.mention, inline=True)
    await post_embed(interaction, embed, channel)


@bot.tree.command(name="embed_giveaway", description="Post a giveaway announcement embed")
@app_commands.checks.has_permissions(manage_messages=True)
async def embed_giveaway(
    interaction: discord.Interaction,
    prize: str,
    end_time: str,
    how_to_enter: str,
    channel: discord.TextChannel = None
):
    embed = discord.Embed(
        title="🎉 Giveaway",
        description=f"**Prize**\n{prize[:900]}\n\n**How to enter**\n{how_to_enter[:1800]}",
        color=discord.Color.gold()
    )
    embed.add_field(name="Ends", value=end_time[:1024], inline=False)
    embed.set_footer(text="This command posts an announcement; it does not draw winners automatically.")
    await post_embed(interaction, embed, channel)


@bot.tree.command(name="embed_poll", description="Post a poll embed with reaction choices")
async def embed_poll(
    interaction: discord.Interaction,
    question: str,
    option_one: str,
    option_two: str,
    channel: discord.TextChannel = None
):
    target = channel or interaction.channel
    embed = discord.Embed(
        title="📊 " + question[:240],
        description=f"🇦 **{option_one[:900]}**\n🇧 **{option_two[:900]}**",
        color=discord.Color.blurple()
    )
    try:
        message = await target.send(embed=embed)
        await message.add_reaction("🇦")
        await message.add_reaction("🇧")
        await interaction.response.send_message(
            f"Poll posted in {target.mention}.", ephemeral=True
        )
    except discord.Forbidden:
        await interaction.response.send_message(
            "I need permission to send messages, embed links and add reactions.",
            ephemeral=True
        )


@bot.tree.command(name="embed_suggestion", description="Post a suggestion card")
async def embed_suggestion(
    interaction: discord.Interaction,
    suggestion: str,
    channel: discord.TextChannel = None
):
    embed = discord.Embed(
        title="💡 Community Suggestion",
        description=suggestion[:4000],
        color=discord.Color.green()
    )
    embed.add_field(name="Suggested by", value=interaction.user.mention)
    target = channel or interaction.channel
    try:
        message = await target.send(embed=embed)
        await message.add_reaction("👍")
        await message.add_reaction("👎")
        await interaction.response.send_message(
            f"Suggestion posted in {target.mention}.", ephemeral=True
        )
    except discord.Forbidden:
        await interaction.response.send_message(
            "I need permission to send messages, embed links and add reactions.",
            ephemeral=True
        )


@bot.tree.command(name="embed_links", description="Post a useful links embed")
@app_commands.checks.has_permissions(manage_messages=True)
async def embed_links(
    interaction: discord.Interaction,
    description: str,
    website_url: str = None,
    rules_url: str = None,
    support_url: str = None,
    channel: discord.TextChannel = None
):
    embed = discord.Embed(
        title="Useful Links",
        description=description[:2500],
        color=discord.Color.from_rgb(150, 120, 190)
    )
    for label, url in (
        ("Website", website_url), ("Rules", rules_url), ("Support", support_url)
    ):
        if url:
            if not re.match(r"^https?://", url, re.IGNORECASE):
                return await interaction.response.send_message(
                    f"{label} link must start with http:// or https://.", ephemeral=True
                )
            embed.add_field(name=label, value=f"[Open {label}]({url})", inline=True)
    await post_embed(interaction, embed, channel)


@bot.tree.command(name="embed_staff", description="Post a staff team information embed")
@app_commands.checks.has_permissions(manage_guild=True)
async def embed_staff(
    interaction: discord.Interaction,
    staff_roles: str,
    how_to_apply: str = "Contact the server staff for application information.",
    channel: discord.TextChannel = None
):
    embed = discord.Embed(
        title="Staff Team",
        description=f"**Our team**\n{staff_roles[:2000]}\n\n**How to apply**\n{how_to_apply[:1500]}",
        color=discord.Color.from_rgb(183, 130, 95)
    )
    await post_embed(interaction, embed, channel)


@bot.tree.command(name="embed_faq", description="Post a frequently asked questions embed")
@app_commands.checks.has_permissions(manage_messages=True)
async def embed_faq(
    interaction: discord.Interaction,
    question_one: str,
    answer_one: str,
    question_two: str = None,
    answer_two: str = None,
    channel: discord.TextChannel = None
):
    embed = discord.Embed(
        title="Frequently Asked Questions",
        color=discord.Color.from_rgb(150, 120, 190)
    )
    embed.add_field(name=question_one[:256], value=answer_one[:1024], inline=False)
    if question_two and answer_two:
        embed.add_field(name=question_two[:256], value=answer_two[:1024], inline=False)
    await post_embed(interaction, embed, channel)


@bot.tree.command(name="embed_serverinfo", description="Post server statistics in an embed")
@app_commands.checks.has_permissions(manage_messages=True)
async def embed_serverinfo(interaction: discord.Interaction, channel: discord.TextChannel = None):
    guild = interaction.guild
    embed = discord.Embed(
        title=guild.name,
        description=guild.description or "Server information",
        color=discord.Color.from_rgb(150, 120, 190)
    )
    embed.add_field(name="Members", value=str(guild.member_count), inline=True)
    embed.add_field(name="Channels", value=str(len(guild.channels)), inline=True)
    embed.add_field(name="Roles", value=str(len(guild.roles)), inline=True)
    embed.add_field(name="Created", value=discord.utils.format_dt(guild.created_at, style="D"), inline=True)
    if guild.icon:
        embed.set_thumbnail(url=guild.icon.url)
    await post_embed(interaction, embed, channel)


@bot.tree.command(name="embed_userinfo", description="Post a member information embed")
@app_commands.checks.has_permissions(manage_messages=True)
async def embed_userinfo(
    interaction: discord.Interaction,
    member: discord.Member,
    channel: discord.TextChannel = None
):
    embed = discord.Embed(
        title=f"Member: {member}",
        color=discord.Color.from_rgb(150, 120, 190)
    )
    embed.add_field(name="Display name", value=member.display_name, inline=True)
    embed.add_field(name="User ID", value=str(member.id), inline=True)
    embed.add_field(name="Joined", value=discord.utils.format_dt(member.joined_at, style="D") if member.joined_at else "Unknown", inline=True)
    embed.add_field(name="Created", value=discord.utils.format_dt(member.created_at, style="D"), inline=True)
    embed.add_field(name="Top role", value=member.top_role.mention, inline=True)
    embed.set_thumbnail(url=member.display_avatar.url)
    await post_embed(interaction, embed, channel)


@bot.tree.command(name="embed_roleinfo", description="Post role details in an embed")
@app_commands.checks.has_permissions(manage_roles=True)
async def embed_roleinfo(
    interaction: discord.Interaction,
    role: discord.Role,
    channel: discord.TextChannel = None
):
    embed = discord.Embed(
        title=f"Role: {role.name}",
        color=role.color if role.color.value else discord.Color.from_rgb(150, 120, 190)
    )
    embed.add_field(name="Role ID", value=str(role.id), inline=True)
    embed.add_field(name="Members", value=str(len(role.members)), inline=True)
    embed.add_field(name="Mentionable", value="Yes" if role.mentionable else "No", inline=True)
    embed.add_field(name="Hoisted", value="Yes" if role.hoist else "No", inline=True)
    embed.add_field(name="Position", value=str(role.position), inline=True)
    await post_embed(interaction, embed, channel)


@bot.tree.command(name="embed_edit", description="Edit an existing bot embed message")
@app_commands.checks.has_permissions(manage_messages=True)
async def embed_edit(
    interaction: discord.Interaction,
    message_id: str,
    title: str,
    description: str,
    color: str = "#9678BE"
):
    try:
        target_id = int(message_id)
        embed = discord.Embed(
            title=title[:256],
            description=description[:4000],
            color=parse_embed_colour(color)
        )
    except (ValueError, TypeError):
        return await interaction.response.send_message(
            "Enter a valid message ID and 6-digit hex colour.", ephemeral=True
        )
    try:
        message = await interaction.channel.fetch_message(target_id)
        if message.author.id != bot.user.id:
            return await interaction.response.send_message(
                "I can only edit messages sent by this bot.", ephemeral=True
            )
        await message.edit(content=None, embed=embed)
        await interaction.response.send_message("Embed updated.", ephemeral=True)
    except discord.NotFound:
        await interaction.response.send_message("I couldn't find that message in this channel.", ephemeral=True)
    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to edit that message.", ephemeral=True)


@bot.tree.command(name="embed_delete", description="Delete one of the bot's embed messages")
@app_commands.checks.has_permissions(manage_messages=True)
async def embed_delete(interaction: discord.Interaction, message_id: str):
    try:
        message = await interaction.channel.fetch_message(int(message_id))
        if message.author.id != bot.user.id:
            return await interaction.response.send_message(
                "I can only delete messages sent by this bot.", ephemeral=True
            )
        await message.delete()
        await interaction.response.send_message("Embed message deleted.", ephemeral=True)
    except ValueError:
        await interaction.response.send_message("Enter a valid message ID.", ephemeral=True)
    except discord.NotFound:
        await interaction.response.send_message("I couldn't find that message in this channel.", ephemeral=True)
    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to delete that message.", ephemeral=True)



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
