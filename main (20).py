import contextvars
import copy
import re
import base64
import platform
import sys
import time
import csv
import os
import unicodedata
from PIL import ImageOps
import io
from PIL import Image, ImageDraw, ImageFont
from urllib.parse import urlparse
import aiohttp
from discord.ext import tasks
import asyncio
import random
import json
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands

TOKEN = "PASTE_YOUR_BOT_TOKEN"
SERVER_ID = 123456789012345678  # replace with your Server ID

server = discord.Object(id=SERVER_ID)


def make_intents():
    intents = discord.Intents.default()
    intents.message_content = True  # needed for transcripts
    intents.members = True  # needed for bulk role and nickname commands
    return intents


class MyBot(discord.Client):
    def __init__(self):
        super().__init__(
            intents=make_intents(),
            allowed_mentions=discord.AllowedMentions(everyone=False),
        )
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        self.tree.copy_global_to(guild=server)
        await self.tree.sync(guild=server)


bot = MyBot()
admin = app_commands.default_permissions(administrator=True)


async def private(interaction, text):
    await interaction.response.send_message(text, ephemeral=True)


def parse_time(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M").astimezone()


@bot.event
async def on_ready():
    print(f"Online as {bot.user}")


@bot.tree.error
async def on_error(interaction: discord.Interaction, error):
    text = f"Failed: {getattr(error, 'original', error)}"
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await private(interaction, text)


@bot.tree.command(description="Check if the bot is working")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message("Pong!")


@bot.tree.command(description="Say hello")
async def hello(interaction: discord.Interaction):
    await interaction.response.send_message(f"Hello {interaction.user.mention}! 👋")


@bot.tree.command(description="Send a message (emojis work too)")
@admin
async def say(interaction: discord.Interaction, channel: discord.TextChannel, message: str):
    await channel.send(message)
    await private(interaction, "Sent!")


@bot.tree.command(description="Mention someone with a message")
@admin
async def mention(interaction: discord.Interaction, member: discord.Member, message: str):
    await interaction.response.send_message(f"{member.mention} {message}")


@bot.tree.command(description="Reply to a message in this channel")
@admin
async def reply(interaction: discord.Interaction, message_id: str, text: str):
    target = await interaction.channel.fetch_message(int(message_id))
    await target.reply(text)
    await private(interaction, "Replied!")


@bot.tree.command(description="React to a message with an emoji")
@admin
async def react(interaction: discord.Interaction, message_id: str, emoji: str):
    target = await interaction.channel.fetch_message(int(message_id))
    await target.add_reaction(emoji)
    await private(interaction, "Reacted!")


@bot.tree.command(description="Give a role")
@admin
async def addrole(interaction: discord.Interaction, member: discord.Member, role: discord.Role):
    await member.add_roles(role)
    await private(interaction, f"Added {role.name} to {member.display_name}")


@bot.tree.command(description="Remove a role")
@admin
async def removerole(interaction: discord.Interaction, member: discord.Member, role: discord.Role):
    await member.remove_roles(role)
    await private(interaction, f"Removed {role.name} from {member.display_name}")


@bot.tree.command(description="Create a server event")
@app_commands.describe(start="Like 2027-01-10 18:00")
@admin
async def event(interaction: discord.Interaction, name: str, start: str,
                minutes: int = 60, place: str = "Discord"):
    start_time = parse_time(start)
    created = await interaction.guild.create_scheduled_event(
        name=name,
        start_time=start_time,
        end_time=start_time + timedelta(minutes=minutes),
        entity_type=discord.EntityType.external,
        privacy_level=discord.PrivacyLevel.guild_only,
        location=place,
    )
    await interaction.response.send_message(f"📅 Event created: {created.url}")


FILE = "schedules.json"


def load():
    try:
        with open(FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save(data):
    with open(FILE, "w") as f:
        json.dump(data, f)


async def sync_event(guild, d):
    """Update the server event, or create it if it is missing."""
    when = datetime.fromisoformat(d["time"])
    people = []
    for label, key in (("Judge", "judge"), ("Recorder", "recorder")):
        if d[key]:
            member = await guild.fetch_member(d[key])
            people.append(f"{label}: {member.display_name}")
    if d["description"]:
        people.append(d["description"])
    fields = dict(name=d["name"], description="\n".join(people)[:1000])

    old = None
    if d.get("event"):
        try:
            old = await guild.fetch_scheduled_event(d["event"])
        except discord.NotFound:
            pass
    done = (discord.EventStatus.completed, discord.EventStatus.cancelled)
    if old and old.status not in done:
        if old.start_time != when:
            fields.update(start_time=when, end_time=when + timedelta(hours=1))
        await old.edit(**fields)
    elif when > discord.utils.utcnow():
        new = await guild.create_scheduled_event(
            start_time=when,
            end_time=when + timedelta(hours=1),
            entity_type=discord.EntityType.external,
            privacy_level=discord.PrivacyLevel.guild_only,
            location="Discord",
            **fields,
        )
        d["event"] = new.id


SFILE = "settings.json"


def settings():
    try:
        with open(SFILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


THUMBS = "thumbnails"
IMAGE_TYPES = (".png", ".jpg", ".jpeg", ".webp")


def load_font(size):
    try:
        return ImageFont.truetype("font.ttf", size)
    except OSError:
        return ImageFont.load_default(size=size)


def pick_thumbnail():
    """A random file name from the thumbnails folder, or None."""
    try:
        return random.choice([f for f in os.listdir(THUMBS)
                              if f.lower().endswith(IMAGE_TYPES)])
    except (OSError, IndexError):
        return None


def background(name):
    try:
        with Image.open(os.path.join(THUMBS, name or pick_thumbnail() or "")) as picture:
            return ImageOps.fit(picture.convert("RGB"), (1280, 720))
    except OSError:
        return None


def make_banner(a, b, title, stage="", info=(), thumb=None):
    """Logo, tournament, group/round, teams and a details panel."""
    custom = background(thumb)
    img = (custom or Image.new("RGB", (1280, 720), (16, 18, 34))).convert("RGBA")
    shade = Image.new("RGBA", img.size, (5, 8, 20, 120))
    panel = ImageDraw.Draw(shade)
    gold, pink = (255, 190, 70), (240, 70, 100)
    if stage:
        half = load_font(24).getlength(stage) / 2 + 30
        panel.rounded_rectangle([640 - half, 190, 640 + half, 238], 24,
                                fill=(10, 12, 24, 215), outline=gold, width=2)
    if info:
        panel.rounded_rectangle([250, 525, 1030, 655], 20,
                                fill=(10, 12, 28, 210), outline=pink, width=2)
    img = Image.alpha_composite(img, shade)
    draw = ImageDraw.Draw(img)

    def fit(value, size, width):
        value = unicodedata.normalize("NFKC", value)
        font = load_font(size)
        while size > 16 and font.getlength(value) > width:
            size -= 2
            font = load_font(size)
        return value, font

    def text(x, y, value, size, width, color="white"):
        value, font = fit(value, size, width)
        draw.text((x, y), value, font=font, fill=color, anchor="mm",
                  stroke_width=2, stroke_fill=(0, 0, 0))

    def glow_text(y, value, size, width):
        """Text filled with a pink to gold gradient."""
        value, font = fit(value, size, width)
        mask = Image.new("L", img.size, 0)
        ImageDraw.Draw(mask).text((640, y), value, font=font, fill=255, anchor="mm")
        box = mask.getbbox()
        if not box:
            return
        colors = Image.new("RGBA", img.size)
        paint = ImageDraw.Draw(colors)
        for x in range(box[0], box[2]):
            k = (x - box[0]) / max(1, box[2] - box[0] - 1)
            paint.line([(x, box[1]), (x, box[3])],
                       fill=tuple(int(p + (g - p) * k) for p, g in zip(pink, gold)))
        draw.text((644, y + 4), value, font=font, fill=(0, 0, 0), anchor="mm")
        img.paste(colors, (0, 0), mask)

    try:
        with Image.open("logo.png") as picture:
            logo = ImageOps.fit(picture.convert("RGBA"), (100, 100))
        circle = Image.new("L", (100, 100), 0)
        ImageDraw.Draw(circle).ellipse([0, 0, 99, 99], fill=255)
        img.paste(logo, (590, 18), circle)
        draw.ellipse([588, 16, 692, 120], outline=gold, width=3)
    except OSError:
        pass
    glow_text(155, title.upper(), 56, 1100)
    if stage:
        text(640, 214, stage, 24, 700)
    text(300, 365, a.upper(), 68, 430)
    text(980, 365, b.upper(), 68, 430)
    glow_text(365, "VS", 160, 260)
    draw.line([(90, 420), (510, 420)], fill=pink, width=4)
    draw.line([(770, 420), (1190, 420)], fill=gold, width=4)
    for i, (label, value) in enumerate(info):
        x = 640 + (i - (len(info) - 1) / 2) * 260
        text(x, 562, label, 20, 230, (160, 170, 195))
        text(x, 612, value, 30, 235)
    out = io.BytesIO()
    img.convert("RGB").save(out, "PNG", compress_level=1)
    out.seek(0)
    return discord.File(out, "match.png")


def draw_banner(d):
    a, _, b = d["name"].partition(" vs ")
    a, b = d.get("teams") or (a, b)
    when = datetime.fromisoformat(d["time"])
    server = d.get("server", "Discord")
    info = [("DATE", f"{when:%A, %d-%m-%y}".upper()),
            ("TIME", f"{when:%H:%M} UTC"), ("SERVER", server)]
    return make_banner(a, b, d.get("tour") or server, d.get("stage", ""),
                       info, d.get("thumb"))


async def banner_for(d):
    # drawing runs in a thread so the bot keeps answering meanwhile
    return await asyncio.to_thread(draw_banner, d)


def schedule_embed(d):
    when = datetime.fromisoformat(d["time"])
    first, _, second = d["name"].partition(" vs ")
    e = discord.Embed(title=f"⚔️ {first}  VS  {second}"[:256], color=0xF5B700)
    e.description = (f"> 🗓️ **{when:%A, %d %B %Y}**\n"
                     f"> 🕒 **{when:%H:%M} UTC**\n"
                     f"> 🌍 Your time: {discord.utils.format_dt(when, 'F')}\n"
                     f"> ⏳ Starts {discord.utils.format_dt(when, 'R')}")
    e.add_field(name="🔴 Captain 1", value=f"<@{d['c1']}>")
    e.add_field(name="🔵 Captain 2", value=f"<@{d['c2']}>")
    e.add_field(name="\u200b", value="\u200b")
    for label, key in (("⚖️ Judge", "judge"), ("🎥 Recorder", "recorder")):
        e.add_field(name=label, value=f"✅ <@{d[key]}>" if d[key] else "🟢 **Open**")
    e.add_field(name="\u200b", value="\u200b")
    if d["description"]:
        e.add_field(name="📝 Note", value=d["description"][:1000], inline=False)
    e.set_image(url="attachment://match.png")
    return e


MATCH_LENGTH = timedelta(minutes=20)


def clash(d, user_id, key):
    """Another schedule this person holds within one match length, or None."""
    when = datetime.fromisoformat(d["time"])
    for other_key, other in load().items():
        if (other_key != key and not other.get("done")
                and user_id in (other["judge"], other["recorder"])
                and abs(datetime.fromisoformat(other["time"]) - when) < MATCH_LENGTH):
            return other


def clash_text(other):
    when = datetime.fromisoformat(other["time"])
    return (f"Time clash: already staffing **{other['name']}** at "
            f"{when:%d %b %H:%M} UTC. Pick a time at least 20 minutes apart.")


async def add_staff(guild, d, previous=()):
    """Let the judge and recorder into the match room; remove replaced staff."""
    if d.get("done"):
        return
    channel = guild.get_channel(d["channel"])
    if not channel:
        return
    keep = {d["judge"], d["recorder"], d["c1"], d["c2"]}
    changes = [(uid, True) for uid in {d["judge"], d["recorder"]} if uid]
    changes += [(uid, False) for uid in set(previous) if uid and uid not in keep]
    for user_id, allowed in changes:
        try:
            member = await guild.fetch_member(user_id)
            if allowed:
                await channel.set_permissions(member, view_channel=True,
                                              send_messages=True,
                                              read_message_history=True)
            else:
                await channel.set_permissions(member, overwrite=None)
        except discord.HTTPException as e:
            print(f"Could not change room access: {e}")


async def celebrate(message, d, job, user):
    """Show the updated card on the staff post."""
    icon = "⚖️" if job == "judge" else "🎥"
    try:
        e = schedule_embed(d)
        e.color = 0x2ECC71
        e.title = f"✅ {d['name']}"
        e.set_footer(text=f"{icon} {job.title()}: {user.display_name}")
        await message.edit(embed=e, view=claim_view(d))
    except discord.HTTPException:
        pass


class Claim(discord.ui.DynamicItem[discord.ui.Button],
            template=r"claim:(?P<job>judge|recorder):(?P<key>[0-9]+)"):
    def __init__(self, job, key, taken=False):
        self.job, self.key = job, key
        super().__init__(discord.ui.Button(
            label=f"{job.title()} Taken" if taken else f"Take {job.title()}",
            style=discord.ButtonStyle.danger if taken else discord.ButtonStyle.success,
            disabled=taken, custom_id=f"claim:{job}:{key}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["job"], match["key"])

    async def callback(self, interaction: discord.Interaction):
        role = settings().get(f"{self.job}_role")
        if not role or not interaction.user.get_role(role):
            return await private(interaction, f"Only the {self.job} role can take this.")
        data = load()
        d = data.get(self.key)
        if not d:
            return await private(interaction, "This schedule was deleted.")
        if d[self.job]:
            return await private(interaction, "Already taken.")
        busy = clash(d, interaction.user.id, self.key)
        if busy:
            return await private(interaction, clash_text(busy))
        d[self.job] = interaction.user.id
        save(data)
        await interaction.response.defer()
        await interaction.message.edit(view=claim_view(d))
        await add_staff(interaction.guild, d)
        await sync_event(interaction.guild, d)
        room_channel = interaction.guild.get_channel(d["channel"])
        if room_channel:
            await announce_staff(room_channel, self.job, interaction.user.id)
        await celebrate(interaction.message, d, self.job, interaction.user)
        try:
            main = await room_channel.fetch_message(d["message"])
            await main.edit(embed=schedule_embed(d))
        except (discord.HTTPException, AttributeError):
            pass


def claim_view(d):
    view = discord.ui.View(timeout=None)
    for job in ("judge", "recorder"):
        view.add_item(Claim(job, d["key"], bool(d[job])))
    return view


async def set_room_state(guild, d, state):
    """Change the room name color: 🟠 waiting, 🟢 scheduled, 🔴 live."""
    for t in tload().values():
        for match_id, channel_id in t["rooms"].items():
            if channel_id != d["channel"]:
                continue
            channel = guild.get_channel(channel_id)
            if not channel:
                return
            base = channel.name.lstrip("🟠🟢🔴✅")
            try:
                await channel.edit(name=f"{state}{base}"[:100])
            except discord.HTTPException:
                pass
            return


@tasks.loop(minutes=1)
async def live_loop():
    guild = bot.get_guild(SERVER_ID)
    if not guild:
        return
    data = load()
    for key, d in data.items():
        when = datetime.fromisoformat(d["time"])
        now = discord.utils.utcnow()
        if now >= when and not d.get("live") and not d.get("done"):
            d["live"] = True
            save(data)
            await set_room_state(guild, d, "🔴")
            room_channel = guild.get_channel(d["channel"])
            if room_channel:
                await room_channel.send(f"🔴 **LIVE NOW**: {d['name']}")


@live_loop.before_loop
async def before_live():
    await bot.wait_until_ready()


async def sync_message(guild, d):
    """Refresh the schedule post and the staff post."""
    channel = await guild.fetch_channel(d["channel"])
    try:
        message = await channel.fetch_message(d["message"])
        await message.edit(content=None, embed=schedule_embed(d),
                           attachments=[await banner_for(d)])
    except discord.NotFound:
        message = await channel.send(embed=schedule_embed(d), file=await banner_for(d))
        d["message"] = message.id
    staff = guild.get_channel(d.get("staff_channel") or 0)
    if staff:
        try:
            post = await staff.fetch_message(d["staff_message"])
            await post.edit(embed=schedule_embed(d), attachments=[await banner_for(d)],
                            view=claim_view(d))
        except discord.NotFound:
            pass


async def pick_schedule(interaction: discord.Interaction, current: str):
    choices = []
    for key, d in load().items():
        label = f"{d['name']} - {datetime.fromisoformat(d['time']):%d %b %H:%M} UTC"
        if current.lower() in label.lower():
            choices.append(app_commands.Choice(name=label[:100], value=key))
    return choices[-25:]


Hour = app_commands.Range[int, 0, 23]
Minute = app_commands.Range[int, 0, 59]
Day = app_commands.Range[int, 1, 31]
Month = app_commands.Range[int, 1, 12]
Year = app_commands.Range[int, 2026, 2100]


@bot.tree.command(description="Create a match schedule (time in UTC)")
@admin
async def schedule_create(
    interaction: discord.Interaction,
    captain1: discord.Member, captain2: discord.Member,
    hour: Hour, minute: Minute, day: Day, month: Month, year: Year,
    judge: discord.Member = None, recorder: discord.Member = None,
    description: str = None,
):
    when = datetime(year, month, day, hour, minute, tzinfo=timezone.utc)
    if when <= discord.utils.utcnow():
        return await private(interaction, "Pick a time in the future (UTC).")
    check = {"time": when.isoformat()}
    for person in (judge, recorder):
        busy = person and clash(check, person.id, None)
        if busy:
            return await private(interaction, f"{person.display_name}: {clash_text(busy)}")
    await interaction.response.defer()
    d = {
        "name": f"{captain1.display_name} vs {captain2.display_name}"[:100],
        "c1": captain1.id, "c2": captain2.id, "time": when.isoformat(),
        "judge": judge.id if judge else None,
        "recorder": recorder.id if recorder else None,
        "description": description, "channel": interaction.channel_id,
        "event": None, "thumb": pick_thumbnail(),
    }
    guild = interaction.guild
    d["server"] = guild.name
    try:
        if guild.icon:
            await guild.icon.with_format("png").save("logo.png")
        # in a match room, take the tournament, round and teams from Challonge
        for name, t in tload().items():
            match_id = next((k for k, v in t["rooms"].items()
                             if v == interaction.channel_id), None)
            if match_id:
                people, matches = await bracket(t)
                m = next(x for x in matches if str(x["id"]) == match_id)
                d.update(tour=name, stage=m["stage"], teams=[
                    people[m["player1_id"]]["name"], people[m["player2_id"]]["name"]])
                break
    except (ValueError, KeyError, StopIteration, discord.HTTPException) as e:
        print(f"Thumbnail details unavailable: {e}")
    await add_staff(interaction.guild, d)
    message = await interaction.channel.send(
        f"<@{captain1.id}> <@{captain2.id}>", embed=schedule_embed(d), file=await banner_for(d))
    d["key"] = str(message.id)
    d["message"] = message.id
    key = str(message.id)
    data = load()
    data[key] = d
    save(data)
    await sync_event(interaction.guild, d)
    data = load()
    data[key] = d
    save(data)
    cfg = settings()
    staff = interaction.guild.get_channel(cfg.get("schedule_channel", 0))
    if staff:
        post = await staff.send(embed=schedule_embed(d), file=await banner_for(d),
                                view=claim_view(d))
        d.update(staff_channel=staff.id, staff_message=post.id)
        data = load()
        data[key] = d
        save(data)
    thumbs = interaction.guild.get_channel(cfg.get("thumbnail_channel", 0))
    if thumbs:
        await thumbs.send(d["name"], file=await banner_for(d))
    if d["judge"] or d["recorder"]:
        await staff_assigned(interaction.channel, d, interaction.user)
    await set_room_state(interaction.guild, d, "🟢")
    await interaction.followup.send("✅ Match scheduled successfully. Thumbnail generated.")


@bot.tree.command(description="Change a schedule (fill only what changes)")
@app_commands.autocomplete(schedule=pick_schedule)
@admin
async def schedule_update(
    interaction: discord.Interaction, schedule: str,
    hour: Hour = None, minute: Minute = None, day: Day = None,
    month: Month = None, year: Year = None,
    judge: discord.Member = None, recorder: discord.Member = None,
    description: str = None,
):
    d = load().get(schedule)
    if not d:
        return await private(interaction, "Schedule not found. Pick from the list.")
    changes = {k: v for k, v in dict(hour=hour, minute=minute, day=day,
                                     month=month, year=year).items() if v is not None}
    if changes:
        when = datetime.fromisoformat(d["time"]).replace(**changes)
        if when <= discord.utils.utcnow():
            return await private(interaction, "Pick a time in the future (UTC).")
        d["time"] = when.isoformat()
        d["live"] = False
    previous = (d["judge"], d["recorder"])
    if judge:
        d["judge"] = judge.id
    if recorder:
        d["recorder"] = recorder.id
    if description:
        d["description"] = description
    if changes or judge or recorder:
        for user_id in {d["judge"], d["recorder"]} - {None}:
            busy = clash(d, user_id, schedule)
            if busy:
                return await private(interaction, f"<@{user_id}> {clash_text(busy)}")
    await interaction.response.defer(ephemeral=True)
    await add_staff(interaction.guild, d, previous)
    await sync_message(interaction.guild, d)
    await sync_event(interaction.guild, d)
    data = load()
    data[schedule] = d
    save(data)
    await interaction.followup.send("Schedule updated.", ephemeral=True)


@bot.tree.command(description="Restore a schedule message and event")
@app_commands.autocomplete(schedule=pick_schedule)
@admin
async def schedule_refresh(interaction: discord.Interaction, schedule: str):
    d = load().get(schedule)
    if not d:
        return await private(interaction, "Schedule not found. Pick from the list.")
    await interaction.response.defer(ephemeral=True)
    await add_staff(interaction.guild, d)
    await sync_message(interaction.guild, d)
    await sync_event(interaction.guild, d)
    data = load()
    data[schedule] = d
    save(data)
    await interaction.followup.send("Schedule refreshed.", ephemeral=True)


@bot.tree.command(description="Delete a schedule and its event")
@app_commands.autocomplete(schedule=pick_schedule)
@admin
async def schedule_delete(interaction: discord.Interaction, schedule: str):
    d = load().get(schedule)
    if not d:
        return await private(interaction, "Schedule not found. Pick from the list.")
    await interaction.response.defer(ephemeral=True)
    try:
        channel = await interaction.guild.fetch_channel(d["channel"])
        await (await channel.fetch_message(d["message"])).delete()
    except discord.NotFound:
        pass
    staff = interaction.guild.get_channel(d.get("staff_channel") or 0)
    if staff:
        try:
            await (await staff.fetch_message(d["staff_message"])).delete()
        except discord.NotFound:
            pass
    if d["event"]:
        try:
            await (await interaction.guild.fetch_scheduled_event(d["event"])).delete()
        except discord.NotFound:
            pass
    data = load()
    data.pop(schedule, None)
    save(data)
    await interaction.followup.send("Schedule deleted.", ephemeral=True)


@bot.tree.command(description="Send a message to all text channels")
@app_commands.describe(category="Only this category (optional)")
@admin
async def announce(interaction: discord.Interaction, message: str,
                   category: discord.CategoryChannel = None):
    await interaction.response.defer(ephemeral=True)
    channels = category.text_channels if category else interaction.guild.text_channels
    sent = failed = 0
    for channel in channels:
        try:
            await channel.send(message)
            sent += 1
        except discord.HTTPException:
            failed += 1
    await interaction.followup.send(f"Sent to {sent} channels, failed in {failed}", ephemeral=True)


COLORS = {
    "Red": 0xE74C3C, "Blue": 0x3498DB, "Green": 0x2ECC71, "Yellow": 0xF1C40F,
    "Orange": 0xE67E22, "Purple": 0x9B59B6, "Pink": 0xFF69B4, "Cyan": 0x1ABC9C,
    "White": 0xFFFFFF, "Black": 0x010101, "Grey": 0x95A5A6, "Gold": 0xFFD700,
}


@bot.tree.command(description="Create a new role")
@app_commands.describe(color="Pick a color (optional)")
@app_commands.choices(color=[app_commands.Choice(name=n, value=v) for n, v in COLORS.items()])
@admin
async def createrole(interaction: discord.Interaction, name: str,
                     color: app_commands.Choice[int] = None):
    colour = discord.Colour(color.value) if color else discord.Colour.default()
    role = await interaction.guild.create_role(name=name, colour=colour)
    await private(interaction, f"Created role {role.name}")


@bot.tree.command(description="Delete a role permanently")
@admin
async def deleterole(interaction: discord.Interaction, role: discord.Role):
    name = role.name
    await role.delete()
    await private(interaction, f"Deleted role {name}")


MAPS = [
    "Storm Classic (Old)", "Polar Frontier", "Arctic", "Storm (2024)",
    "Islands of Icelands", "Rising Fortress", "Old Factory",
    "Monstrous Maelstrom", "Hidden Dragon", "Two Samurai",
    "Arid Frontier", "Viking Bay", "Greenland", "Lost City",
]


@bot.tree.command(description="Pick random maps")
@app_commands.describe(number="How many maps")
async def maps(interaction: discord.Interaction,
               number: app_commands.Range[int, 1, len(MAPS)]):
    picked = random.sample(MAPS, number)
    lines = [f"{i}. {name}" for i, name in enumerate(picked, 1)]
    await interaction.response.send_message("🗺️ **Random Maps**\n" + "\n".join(lines))


@bot.tree.command(description="Start a timer in minutes")
async def timer(interaction: discord.Interaction,
                minutes: app_commands.Range[int, 1, 1440]):
    end = discord.utils.utcnow() + timedelta(minutes=minutes)
    await interaction.response.send_message(
        f"⏳ {minutes} minute timer started. Ends {discord.utils.format_dt(end, 'R')}"
    )
    message = await (await interaction.original_response()).fetch()
    await asyncio.sleep(minutes * 60)
    try:
        await message.edit(content=f"✅ {minutes} minute timer has ended.")
    except discord.NotFound:
        pass
    await interaction.channel.send(f"⏰ {interaction.user.mention} the timer has ended!")


# ===================== TOURNAMENT COMMANDS =====================
TFILE = "tournaments.json"
rooms_lock = asyncio.Semaphore(3)  # how many rooms are created at the same time
delete_lock = asyncio.Lock()
match_locks = {}  # stops the same match getting two rooms
filling = {}  # category id: rooms being created in it right now
admin_only = app_commands.checks.has_permissions(administrator=True)


def tload():
    try:
        with open(TFILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def tsave(data):
    with open(TFILE, "w") as f:
        json.dump(data, f, indent=1)


def get_t(name):
    t = tload().get(name)
    if not t:
        raise ValueError("Tournament not found. Pick it from the list.")
    return t


def link_to_id(link):
    url = urlparse(link if "//" in link else "https://challonge.com/" + link)
    slug = url.path.rstrip("/").split("/")[-1]
    parts = url.netloc.split(".")
    if len(parts) == 3 and parts[0] != "www":
        slug = f"{parts[0]}-{slug}"
    return slug


async def challonge(method, path, key, extra=None):
    url = f"https://api.challonge.com/v1/tournaments/{path}.json"
    if not key:
        raise ValueError("No key saved. Use /tournament edit to add it.")
    params = {"api_key": key, **(extra or {})}
    headers = {"User-Agent": "Mozilla/5.0 (compatible; TournamentBot/1.0)",
               "Accept": "application/json"}
    tries = 3 if method == "GET" else 1
    for attempt in range(tries):
        try:
            async with aiohttp.ClientSession(headers=headers) as s:
                async with s.request(method, url, params=params) as r:
                    status = r.status
                    if status == 200:
                        return await r.json()
        except aiohttp.ClientError:
            status = 0
        if 0 < status < 500:
            raise ValueError(f"Challonge error {status}. Check the key and ID.")
        if attempt < tries - 1:
            await asyncio.sleep(3)
    raise ValueError(f"Challonge server problem ({status or 'no connection'}). Try again later.")


async def bracket(t):
    """Return ({player_id: participant}, [matches])."""
    data = (await challonge("GET", t["id"], t.get("key"),
            {"include_participants": 1, "include_matches": 1}))["tournament"]
    people = {}
    for item in data["participants"]:
        p = item["participant"]
        p["name"] = p.get("name") or p.get("display_name") or "Unknown"
        for pid in [p["id"], *(p.get("group_player_ids") or [])]:
            people[pid] = p
    matches = [m["match"] for m in data["matches"]]
    groups = sorted({m["group_id"] for m in matches if m.get("group_id")})
    for m in matches:
        r = m.get("round") or 0
        stage = f"ROUND: {r}" if r > 0 else f"LOSERS ROUND: {-r}"
        if m.get("group_id"):
            letter = chr(65 + groups.index(m["group_id"]) % 26)
            stage = f"GROUP: {letter}  •  {stage}"
        m["stage"] = stage
    return people, matches


async def find_member(guild, name):
    wanted = name.lstrip("@").lower()
    def matches(m):
        return wanted in (m.name.lower(), m.display_name.lower(),
                          (m.global_name or "").lower())

    found = next((m for m in guild.members if matches(m)), None)
    if found:
        return found
    for m in await guild.query_members(query=name.lstrip("@")[:100], limit=100):
        if matches(m):
            return m


def vs(people, m):
    a = people.get(m["player1_id"], {}).get("name", "TBD")
    b = people.get(m["player2_id"], {}).get("name", "TBD")
    return f"{a} vs {b}"


def pick_match(matches, letter, state, rooms=None):
    for m in matches:
        if m["identifier"].lower() == letter.lower() and m["state"] == state:
            if rooms is None or str(m["id"]) not in rooms:
                return m
    raise ValueError(f"No {state} match '{letter}' available.")


def emoji(key, default):
    """An emoji chosen with /set_emoji, or the default."""
    return settings().get(f"emoji_{key}") or default


async def room_card(guild, name, match, teams, cfg):
    a, b = teams
    ui = discord.ui
    box = ui.Container(accent_colour=discord.Colour(0x2AFF00))
    captains = [await find_member(guild, t) for t in teams]
    pings = " ".join(m.mention for m in captains if m)
    stage = match["stage"]
    group = "N/A"
    if "GROUP: " in stage:
        group = stage.split("GROUP: ")[1].split()[0]
    number = match.get("round") or 0
    box.add_item(ui.TextDisplay(
        f"# {emoji('room', '🎮')} Match Room Created\n"
        f"## {a} {emoji('vs', '🆚')} {b}\n"
        f"{emoji('trophy', '🏆')} **Tournament:** {name}\n"
        f"**Group:** {group} | **Round:** {number}\n{pings}"))
    for i, (team, member) in enumerate(zip(teams, captains), 1):
        box.add_item(ui.Separator())
        picture = (member.display_avatar.url if member else
                   f"https://cdn.discordapp.com/embed/avatars/{i}.png")
        box.add_item(ui.Section(
            f"🎖️ **Team {i}: {team}**\n"
            f"Captain: {member.mention if member else 'not found'}",
            accessory=ui.Thumbnail(picture)))
    box.add_item(ui.Separator())
    lines = []
    for label, field in (("📜 **Rules:**", "rules_channel"),
                         ("🗓️ **Deadline:**", "deadline_channel")):
        if cfg.get(field):
            lines.append(f"{label} <#{cfg[field]}>")
    staff = cfg.get("admin_role")
    lines.append("⏰ Please decide on a schedule and ping "
                 + (f"<@&{staff}>." if staff else "the staff."))
    lines.append(f"-# Match ID: {match['id']} | {guild.name}")
    box.add_item(ui.TextDisplay("\n".join(lines)))
    view = ui.LayoutView(timeout=None)
    view.add_item(box)
    return view


async def announce_staff(channel, job, user_id):
    icon = "👨‍⚖️" if job == "judge" else "🎥"
    await channel.send(f"{icon} <@{user_id}> is set as **{job.title()}** "
                       f"for this match {emoji(job, '🎉')}")


async def staff_assigned(channel, d, by):
    """Card for staff picked while creating the schedule."""
    lines = [f"<@{d[job]}> has been assigned as {job.title()} for this match "
             f"{emoji(job, '🎉')}" for job in ("judge", "recorder") if d[job]]
    done_card = discord.Embed(title="✅ Staff Assigned", color=0x2AFF00,
                              description="\n".join(lines))
    done_card.set_footer(text=f"Scheduled by {by.name}")
    await channel.send(embed=done_card)


def link_text(links):
    """'a b' becomes clickable Link 1 / Link 2 without previews."""
    return "  ".join(f"[Link {i}](<{url}>)" for i, url in enumerate(links.split(), 1))


def set_links_field(card, links):
    for i, field in enumerate(card.fields):
        if field.name == themed("🔗 Recordings"):
            card.remove_field(i)
            break
    if links:
        card.add_field(name="🔗 Recordings", value=link_text(links)[:1024], inline=False)


def record_key(d):
    return f"{d['channel']}-{int(datetime.fromisoformat(d['time']).timestamp())}"


async def update_result_links(guild, key, links):
    """Show the links on the result post. Returns its URL, or None."""
    d = next((x for x in load().values() if record_key(x) == key), None)
    if not d or not d.get("result_message"):
        return None
    channel_id, message_id = d["result_message"]
    try:
        channel = await guild.fetch_channel(channel_id)
        message = await channel.fetch_message(message_id)
        card = message.embeds[0]
        card.set_image(url="attachment://match.png")
        set_links_field(card, links)
        await message.edit(embed=card)
    except (discord.HTTPException, IndexError):
        return None
    return message.jump_url


def live_room(guild, t, key):
    """The match room if it exists and is not closed."""
    channel = guild.get_channel(t["rooms"].get(key) or 0)
    if channel and channel.id not in t.get("closed", []) \
            and not channel.name.startswith("✅"):
        return channel


def set_closed(channel_id, closed):
    data = tload()
    for t in data.values():
        ids_closed = t.setdefault("closed", [])
        if closed and channel_id in t["rooms"].values() and channel_id not in ids_closed:
            ids_closed.append(channel_id)
        elif not closed and channel_id in ids_closed:
            ids_closed.remove(channel_id)
    tsave(data)


async def make_room(guild, name, people, match):
    lock = match_locks.setdefault((name, str(match["id"])), asyncio.Lock())
    async with lock, rooms_lock:
        t = get_t(name)
        key = str(match["id"])
        if live_room(guild, t, key):
            return None
        hidden = discord.PermissionOverwrite(view_channel=False)
        allowed = discord.PermissionOverwrite(view_channel=True, send_messages=True)
        access = {guild.default_role: hidden, guild.me: allowed}
        mentions, missing = [], []
        for pid in (match["player1_id"], match["player2_id"]):
            player = people[pid]["name"]
            member = await find_member(guild, player)
            if member:
                access[member] = allowed
                mentions.append(member.mention)
            else:
                missing.append(player)
        cfg = t.get("settings", {})
        for role_key in ("admin_role", "helper_role"):
            staff = guild.get_role(cfg.get(role_key, 0))
            if staff:
                access[staff] = allowed
        options = [guild.get_channel(cfg.get(f"ticket_open_category_{i}", 0))
                   for i in range(1, 5)]
        category = next((c for c in options
                         if c and len(c.channels) + filling.get(c.id, 0) < 50), None)
        spot = category.id if category else 0
        filling[spot] = filling.get(spot, 0) + 1
        try:
            channel = await guild.create_text_channel(
                f"🟠match-{match['identifier']}-{vs(people, match)}"[:100],
                category=category, overwrites=access,
                topic=f"Tournament: {name} | Match: {match['identifier']}",
            )
        finally:
            filling[spot] -= 1
        data = tload()
        data[name]["rooms"][key] = channel.id
        tsave(data)
        a, b = (people[match[k]]["name"] for k in ("player1_id", "player2_id"))
        card = await room_card(guild, name, match, (a, b), cfg)
        await channel.send(view=card)
        if missing:
            await channel.send("Not found on Discord, add manually: " + ", ".join(missing))
        return channel


async def room_error(guild, text):
    """Show why a room failed, in the console and the bot logs channel."""
    print(text)
    channel = guild.get_channel(settings().get("bot_logs_channel") or 0)
    if channel:
        try:
            await channel.send(f"⚠️ {text}"[:2000])
        except discord.HTTPException:
            pass


async def try_room(guild, name, people, match):
    # one broken match must not stop the other rooms
    try:
        return bool(await make_room(guild, name, people, match))
    except Exception as e:
        await room_error(guild, f"Room error ({name}, match {match['identifier']}): {e}")
        return False


async def make_open_rooms(guild, name):
    people, matches = await bracket(get_t(name))
    made = await asyncio.gather(*(try_room(guild, name, people, m)
                                  for m in matches if m["state"] == "open"))
    return sum(made)


async def open_next_rooms(guild, name):
    """After a score: create the new rooms, then check once more."""
    for wait in (0, 20):
        await asyncio.sleep(wait)
        try:
            await make_open_rooms(guild, name)
        except Exception as e:
            await room_error(guild, f"Auto room error ({name}): {e}")


async def rooms_with_bar(interaction, name):
    people, matches = await bracket(get_t(name))
    jobs = [try_room(interaction.guild, name, people, m)
            for m in matches if m["state"] == "open"]
    made = 0
    for i, job in enumerate(asyncio.as_completed(jobs), 1):
        made += await job
        filled = i * 10 // len(jobs)
        try:
            await interaction.edit_original_response(
                content=f"{emoji('rooms_creating', '🎮')} Creating rooms...\n{'🟩' * filled}{'⬜' * (10 - filled)} "
                        f"{i * 100 // len(jobs)}% ({i}/{len(jobs)})")
        except discord.HTTPException:
            pass
    return made


async def pick_tournament(interaction: discord.Interaction, current: str):
    return [app_commands.Choice(name=n, value=n)
            for n in tload() if current.lower() in n.lower()][:25]


async def done(interaction, text):
    await interaction.followup.send(text[:2000], ephemeral=True)


admins = discord.Permissions(administrator=True)
tournament = app_commands.Group(name="tournament", description="Tournaments")
team = app_commands.Group(name="team", description="Tournament teams")
room = app_commands.Group(name="room", description="Match rooms", default_permissions=admins)
auto_room = app_commands.Group(name="auto_room", description="Automatic rooms",
                               default_permissions=admins)


def ids(**items):
    return {k: v.id for k, v in items.items() if v}


Text = discord.TextChannel
Cat = discord.CategoryChannel


@tournament.command(name="add", description="Add a tournament to the bot")
@admin_only
async def t_add(
    interaction: discord.Interaction,
    name: app_commands.Range[str, 1, 80], id: str, key: str, sheet_link: str,
    admin_role: discord.Role, helper_role: discord.Role,
    attendance_channel: Text, transcript_channel: Text,
    rules_channel: Text, deadline_channel: Text,
    closed_ticket_category: Cat,
    ticket_open_category_1: Cat, ticket_open_category_2: Cat,
    auto_room_creation: bool,
    close_ticket_category_2: Cat = None,
    ticket_open_category_3: Cat = None, ticket_open_category_4: Cat = None,
    result_channel: Text = None,
):
    await interaction.response.defer(ephemeral=True)
    if name in tload():
        raise ValueError("That name is already used.")
    slug = link_to_id(id.strip())
    await challonge("GET", slug, key.strip())
    settings = ids(
        admin_role=admin_role, helper_role=helper_role,
        attendance_channel=attendance_channel, transcript_channel=transcript_channel,
        rules_channel=rules_channel, deadline_channel=deadline_channel,
        closed_ticket_category=closed_ticket_category,
        close_ticket_category_2=close_ticket_category_2,
        ticket_open_category_1=ticket_open_category_1,
        ticket_open_category_2=ticket_open_category_2,
        ticket_open_category_3=ticket_open_category_3,
        ticket_open_category_4=ticket_open_category_4,
        result_channel=result_channel,
    )
    data = tload()
    data[name] = {"id": slug, "key": key.strip(), "sheet_link": sheet_link,
                  "settings": settings, "rooms": {}, "auto": auto_room_creation}
    tsave(data)
    await done(interaction, f"Added {name}")


@tournament.command(name="edit", description="Update a tournament")
@app_commands.autocomplete(name=pick_tournament)
@admin_only
async def t_edit(
    interaction: discord.Interaction, name: str,
    new_name: app_commands.Range[str, 1, 80] = None,
    id: str = None, key: str = None, sheet_link: str = None,
    admin_role: discord.Role = None, helper_role: discord.Role = None,
    attendance_channel: Text = None, transcript_channel: Text = None,
    rules_channel: Text = None, deadline_channel: Text = None,
    closed_ticket_category: Cat = None,
    ticket_open_category_1: Cat = None, ticket_open_category_2: Cat = None,
    auto_room_creation: bool = None,
    close_ticket_category_2: Cat = None,
    ticket_open_category_3: Cat = None, ticket_open_category_4: Cat = None,
    result_channel: Text = None,
):
    await interaction.response.defer(ephemeral=True)
    old = get_t(name)
    slug = link_to_id(id.strip()) if id else old["id"]
    new_key = key.strip() if key else old.get("key")
    if id or key:
        await challonge("GET", slug, new_key)
    data = tload()
    if new_name and new_name != name and new_name in data:
        raise ValueError("That name is already used.")
    t = data.pop(name)
    if slug != t["id"]:
        t["rooms"] = {}
    t.update(id=slug, key=new_key)
    if sheet_link:
        t["sheet_link"] = sheet_link
    if auto_room_creation is not None:
        t["auto"] = auto_room_creation
    t.setdefault("settings", {}).update(ids(
        admin_role=admin_role, helper_role=helper_role,
        attendance_channel=attendance_channel, transcript_channel=transcript_channel,
        rules_channel=rules_channel, deadline_channel=deadline_channel,
        closed_ticket_category=closed_ticket_category,
        close_ticket_category_2=close_ticket_category_2,
        ticket_open_category_1=ticket_open_category_1,
        ticket_open_category_2=ticket_open_category_2,
        ticket_open_category_3=ticket_open_category_3,
        ticket_open_category_4=ticket_open_category_4,
        result_channel=result_channel,
    ))
    data[new_name or name] = t
    tsave(data)
    await done(interaction, "Tournament updated.")


@tournament.command(name="delete", description="Remove a tournament from the bot")
@app_commands.autocomplete(name=pick_tournament)
@admin_only
async def t_delete(interaction: discord.Interaction, name: str):
    get_t(name)
    data = tload()
    del data[name]
    tsave(data)
    await private(interaction, f"Removed {name} (Challonge and channels are unchanged).")


@tournament.command(name="info", description="View tournament details")
@app_commands.autocomplete(name=pick_tournament)
async def t_info(interaction: discord.Interaction, name: str):
    await interaction.response.defer(ephemeral=True)
    t = get_t(name)
    data = (await challonge("GET", t["id"], t.get("key")))["tournament"]
    await done(interaction, f"🏆 **{name}**\nType: {data['tournament_type']}\n"
               f"State: {data['state']}\nTeams: {data['participants_count']}\n"
               f"{data['full_challonge_url']}")


@tournament.command(name="list", description="List all tournaments")
async def t_list(interaction: discord.Interaction):
    await private(interaction, "\n".join(tload())[:2000] or "No tournaments added.")


@team.command(name="list", description="List tournament players")
@app_commands.autocomplete(tournament_name=pick_tournament)
async def team_list(interaction: discord.Interaction, tournament_name: str):
    await interaction.response.defer(ephemeral=True)
    people, _ = await bracket(get_t(tournament_name))
    unique = {p["id"]: p for p in people.values()}.values()
    lines = [f"{p['seed']}. {p['name']}" for p in sorted(unique, key=lambda p: p["seed"])]
    await done(interaction, "\n".join(lines) or "No players yet.")


@team.command(name="info", description="View team information")
@app_commands.autocomplete(tournament_name=pick_tournament)
async def team_info(interaction: discord.Interaction, tournament_name: str, team_name: str):
    await interaction.response.defer(ephemeral=True)
    people, matches = await bracket(get_t(tournament_name))
    p = next((p for p in people.values() if p["name"].lower() == team_name.lower()), None)
    if not p:
        raise ValueError("Team not found. Check /team list.")
    ids = {pid for pid, x in people.items() if x["id"] == p["id"]}
    wins = sum(m["winner_id"] in ids for m in matches)
    losses = sum(m.get("loser_id") in ids for m in matches)
    member = await find_member(interaction.guild, p["name"])
    await done(interaction, f"**{p['name']}**\nSeed: {p['seed']}\nWins: {wins}\n"
               f"Losses: {losses}\nFinal rank: {p.get('final_rank') or '-'}\n"
               f"Discord: {member.mention if member else 'not found'}")


@bot.tree.command(description="Give a role to all tournament players")
@app_commands.autocomplete(tournament_name=pick_tournament)
@admin
async def assign_role(interaction: discord.Interaction, tournament_name: str,
                      role: discord.Role):
    await interaction.response.defer(ephemeral=True)
    people, _ = await bracket(get_t(tournament_name))
    added, missing = 0, []
    for name in {p["name"] for p in people.values()}:
        member = await find_member(interaction.guild, name)
        if member:
            await member.add_roles(role)
            added += 1
        else:
            missing.append(name)
    await done(interaction, f"Added {role.name} to {added} players. "
               f"Not found: {', '.join(missing) or 'none'}")


@room.command(name="available", description="Show matches waiting for a room")
@app_commands.autocomplete(tournament_name=pick_tournament)
async def room_available(interaction: discord.Interaction, tournament_name: str):
    await interaction.response.defer(ephemeral=True)
    t = get_t(tournament_name)
    people, matches = await bracket(t)
    lines = [f"Match {m['identifier']}: {vs(people, m)}" for m in matches
             if m["state"] == "open"
             and not live_room(interaction.guild, t, str(m["id"]))]
    await done(interaction, "\n".join(lines) or "No matches waiting.")


@room.command(name="create", description="Create one match room")
@app_commands.autocomplete(tournament_name=pick_tournament)
@app_commands.describe(match="Match letter from /room available")
async def room_create(interaction: discord.Interaction, tournament_name: str, match: str):
    await interaction.response.defer(ephemeral=True)
    t = get_t(tournament_name)
    people, matches = await bracket(t)
    open_rooms = {k for k in t["rooms"] if live_room(interaction.guild, t, k)}
    m = pick_match(matches, match, "open", open_rooms)
    channel = await make_room(interaction.guild, tournament_name, people, m)
    await done(interaction, f"Created {channel.mention}" if channel else "Room exists.")


@auto_room.command(name="run", description="Create rooms for all open matches now")
@app_commands.autocomplete(tournament_name=pick_tournament)
async def auto_run(interaction: discord.Interaction, tournament_name: str):
    await interaction.response.defer(ephemeral=True)
    made = await rooms_with_bar(interaction, tournament_name)
    await done(interaction, f"{emoji('rooms_created', '✅')} Created {made} rooms.")


@auto_room.command(name="toggle", description="Turn auto rooms on or off")
@app_commands.autocomplete(tournament_name=pick_tournament)
async def auto_toggle(interaction: discord.Interaction, tournament_name: str):
    get_t(tournament_name)
    data = tload()
    data[tournament_name]["auto"] = not data[tournament_name]["auto"]
    tsave(data)
    state = "ON (checks every 2 minutes)" if data[tournament_name]["auto"] else "OFF"
    await private(interaction, f"Auto rooms {state}")


@auto_room.command(name="stop", description="Stop all automatic room creation")
async def auto_stop(interaction: discord.Interaction):
    data = tload()
    for t in data.values():
        t["auto"] = False
    tsave(data)
    await private(interaction, "Automatic room creation stopped.")


async def report(interaction, tournament_name, letter, score1, score2, correcting):
    await interaction.response.defer()
    if score1 == score2:
        raise ValueError("Scores cannot be equal.")
    t = get_t(tournament_name)
    people, matches = await bracket(t)
    if letter:
        m = pick_match(matches, letter, "complete" if correcting else "open")
    else:
        m = next((m for m in matches
                  if t["rooms"].get(str(m["id"])) == interaction.channel_id), None)
        if not m or m["state"] != "open":
            raise ValueError("Use this in an open match room, or give the match letter.")
    path = f"{t['id']}/matches/{m['id']}"
    if correcting:
        await challonge("POST", path + "/reopen", t.get("key"))
    winner = m["player1_id"] if score1 > score2 else m["player2_id"]
    await challonge("PUT", path, t.get("key"), {"match[scores_csv]": f"{score1}-{score2}",
                                  "match[winner_id]": winner})
    # start the next rooms right away, even if closing this one has a problem
    auto = get_t(tournament_name).get("auto")
    if auto:
        run_later(open_next_rooms(interaction.guild, tournament_name))
    result = f"✅ {vs(people, m)}: {score1}-{score2}"
    cfg = settings()
    targets = {cfg.get("match_logs_channel")}
    for channel_id in targets:
        channel = interaction.guild.get_channel(channel_id or 0)
        if channel:
            await channel.send(result)
    room_channel = interaction.guild.get_channel(t["rooms"].get(str(m["id"]), 0))
    if room_channel and not correcting:
        names = vs(people, m).split(" vs ")
        winner_name = names[0] if score1 > score2 else names[1]
        card = discord.Embed(title="✅ Match Updated Successfully", color=0xF39C12)
        card.description = (f"🏆 **Tournament:** {tournament_name}\n"
                            f"🆚 **Match:** {vs(people, m)}\n"
                            f"📊 **Score:** `{score1} - {score2}`\n"
                            f"{gif('winner', '🏅')} **Winner:** {winner_name}\n"
                            f"#️⃣ **Channel:** {room_channel.mention}")
        loser_gif = gif("loser")
        if loser_gif:
            loser_name = names[1] if score1 > score2 else names[0]
            card.description += f"\n{loser_gif} **Loser:** {loser_name}"
        card.set_footer(text=f"Updated by {interaction.user.display_name}")
        member = await find_member(interaction.guild, winner_name)
        if member:
            card.set_thumbnail(url=member.display_avatar.url)
        await room_channel.send(embed=card)
        try:
            await close_room(interaction, room_channel, t)
        except discord.HTTPException as e:
            result += f"\nScore uploaded, but closing failed: {e}"
    if not auto:
        result += "\n⚠️ Auto rooms is OFF. Turn it on with /auto_room toggle."
    await done(interaction, result)


Score = app_commands.Range[int, 0, 999]


@bot.tree.command(description="Upload a score to the Challonge bracket")
@app_commands.autocomplete(tournament_name=pick_tournament)
@app_commands.describe(score1="First player's score", score2="Second player's score")
@admin
async def upload_score(interaction: discord.Interaction, tournament_name: str,
                       score1: Score, score2: Score, match: str = None):
    await report(interaction, tournament_name, match, score1, score2, False)


@bot.tree.command(description="Fix a wrong result in the bracket")
@app_commands.autocomplete(tournament_name=pick_tournament)
@admin
async def correct_bracket(interaction: discord.Interaction, tournament_name: str,
                          match: str, score1: Score, score2: Score):
    await report(interaction, tournament_name, match, score1, score2, True)


Role = discord.Role
BOT_FIELDS = ["owner_role", "admin_role", "staff_role", "challonge_role", "judge_role",
              "recorder_role", "verified_role", "match_logs_channel",
              "transcript_logs_channel", "closed_category", "schedule_channel",
              "results_channel", "bot_logs_channel", "thumbnail_channel"]
STAFF_FIELDS = ["manager_role", "staff_role", "judge_role", "recorder_role",
                "t1_admin_role", "t2_admin_role", "best_staff_role",
                "server_helper_role", "staff_chat_channel", "announcements_channel",
                "instructions_channel", "details_channel", "event_rules_channel"]


def save_settings(changes):
    cfg = settings()
    cfg.update(ids(**changes))
    with open(SFILE, "w") as f:
        json.dump(cfg, f)


def settings_card(title, fields, color):
    cfg = settings()
    lines = []
    for key in fields:
        value = cfg.get(key)
        if not value:
            shown = "*Not set*"
        elif key.endswith("role"):
            shown = f"<@&{value}>"
        else:
            shown = f"<#{value}>"
        label = key.replace("_role", " role").replace("_", " ").title()
        mark = emoji(key, "") if fields is BOT_FIELDS else gif(key)
        lines.append(f"{mark} **{label}:** {shown}".strip())
    return discord.Embed(title=title, description="\n".join(lines), color=color)


settings_group = app_commands.Group(name="settings", description="Bot settings",
                                    default_permissions=admins)
staff_group = app_commands.Group(name="staff", description="Staff settings",
                                 default_permissions=admins)
config_group = app_commands.Group(name="config", description="Staff config",
                                  parent=staff_group)


@settings_group.command(name="edit", description="Set bot roles and channels")
@admin_only
async def settings_edit(
    interaction: discord.Interaction,
    owner_role: Role = None, admin_role: Role = None, staff_role: Role = None,
    challonge_role: Role = None, judge_role: Role = None,
    recorder_role: Role = None, verified_role: Role = None,
    match_logs_channel: Text = None, transcript_logs_channel: Text = None,
    closed_category: Cat = None, schedule_channel: Text = None,
    results_channel: Text = None, bot_logs_channel: Text = None,
    thumbnail_channel: Text = None,
):
    given = locals()
    save_settings({k: given[k] for k in BOT_FIELDS})
    await interaction.response.send_message(
        embed=settings_card("⚙️ Bot Settings Saved", BOT_FIELDS, 0x3498DB), ephemeral=True)


@settings_group.command(name="show", description="Show bot settings")
async def settings_show(interaction: discord.Interaction):
    await interaction.response.send_message(
        embed=settings_card("⚙️ Current Bot Settings", BOT_FIELDS, 0x3498DB))


@staff_group.command(name="setup", description="Set staff roles and channels")
@admin_only
async def staff_setup(
    interaction: discord.Interaction,
    manager_role: Role = None, staff_role: Role = None, judge_role: Role = None,
    recorder_role: Role = None, t1_admin_role: Role = None,
    t2_admin_role: Role = None, best_staff_role: Role = None,
    server_helper_role: Role = None, staff_chat_channel: Text = None,
    announcements_channel: Text = None, instructions_channel: Text = None,
    details_channel: Text = None, event_rules_channel: Text = None,
):
    given = locals()
    save_settings({k: given[k] for k in STAFF_FIELDS})
    await interaction.response.send_message(
        embed=settings_card("✅ Staff Configuration Saved", STAFF_FIELDS, 0x8E44AD),
        ephemeral=True)


@config_group.command(name="view", description="View staff configuration")
async def staff_view(interaction: discord.Interaction):
    await interaction.response.send_message(
        embed=settings_card("✅ Staff Configuration", STAFF_FIELDS, 0x8E44AD))


POSITIONS = {
    "Judge": ["judge_role"],
    "Recorder": ["recorder_role"],
    "Judge + Recorder": ["judge_role", "recorder_role"],
    "T1 Admin": ["t1_admin_role"],
    "T2 Admin": ["t2_admin_role"],
    "Server Helper": ["server_helper_role"],
    "T1 Admin + Helper + Best Staff": ["t1_admin_role", "server_helper_role",
                                       "best_staff_role"],
    "T2 Admin + Helper + Best Staff": ["t2_admin_role", "server_helper_role",
                                       "best_staff_role"],
}
ALL_STAFF = "Complete (remove all staff roles)"
ALL_STAFF_KEYS = ["staff_role", "judge_role", "recorder_role", "t1_admin_role",
                  "t2_admin_role", "best_staff_role", "server_helper_role"]


def configured_roles(guild, keys):
    """Roles saved with /staff setup, plus the labels still missing."""
    cfg = settings()
    roles, missing = [], []
    for key in keys:
        role = guild.get_role(cfg.get(key, 0))
        if role:
            roles.append(role)
        else:
            missing.append(key.replace("_role", "").replace("_", " ").title())
    return roles, missing


def staff_change_card(interaction, user, title, text, position, heading, roles, color):
    card = discord.Embed(title=title, color=color,
                         description=f"{user.mention} {text}")
    card.add_field(name="Position", value=position, inline=False)
    card.add_field(name=heading, inline=False,
                   value=", ".join(r.mention for r in roles) or "None")
    card.set_thumbnail(url=user.display_avatar.url)
    card.set_footer(text=f"Action by {interaction.user.name}")
    return card


@staff_group.command(name="recruit", description="Give a member a staff position")
@app_commands.choices(role=[app_commands.Choice(name=n, value=n) for n in POSITIONS])
@admin_only
async def staff_recruit(interaction: discord.Interaction, user: discord.Member,
                        role: app_commands.Choice[str]):
    await interaction.response.defer()
    wanted, missing = configured_roles(interaction.guild, POSITIONS[role.value])
    if missing:
        return await interaction.followup.send(
            f"Set these first with /staff setup: {', '.join(missing)}")
    staff_roles, _ = configured_roles(interaction.guild, ["staff_role"])
    roles = staff_roles + wanted
    await user.add_roles(*roles, reason=f"Recruited by {interaction.user}")
    card = staff_change_card(interaction, user, "✅ Staff Recruitment Updated",
                             "has been recruited.", role.value, "Roles Added",
                             roles, 0x2AFF00)
    await interaction.followup.send(embed=card)

    cfg = settings()
    chat = interaction.guild.get_channel(cfg.get("staff_chat_channel", 0))
    if not chat:
        return await interaction.followup.send(
            "No welcome sent: set staff_chat_channel with /staff setup.", ephemeral=True)
    lines = [f"👋 **Welcome {user.mention}!** {emoji('welcome', '🎉')}",
             f"You've been assigned as: **{role.value}**", ""]
    links = [(label, cfg.get(key)) for label, key in (
        ("Announcements", "announcements_channel"),
        ("Instructions", "instructions_channel"),
        ("Details Submission", "details_channel"),
        ("Event Rules", "event_rules_channel"))]
    if any(value for _, value in links):
        lines.append("**Important Channels:**")
        lines += [f"• {label}: <#{value}>" for label, value in links if value]
        lines.append("")
    lines.append("**We're excited to have you on board!** 😎")
    await chat.send("\n".join(lines))


@staff_group.command(name="fire", description="Remove a member's staff position")
@app_commands.choices(role=[app_commands.Choice(name=n, value=n)
                            for n in [*POSITIONS, ALL_STAFF]])
@admin_only
async def staff_fire(interaction: discord.Interaction, user: discord.Member,
                     role: app_commands.Choice[str]):
    await interaction.response.defer()
    keys = ALL_STAFF_KEYS if role.value == ALL_STAFF else POSITIONS[role.value]
    wanted, _ = configured_roles(interaction.guild, keys)
    removed = [r for r in wanted if r in user.roles]
    if not removed:
        return await interaction.followup.send(
            f"{user.display_name} doesn't have those roles.")
    await user.remove_roles(*removed, reason=f"Removed by {interaction.user}")
    card = staff_change_card(interaction, user, "✅ Staff Removal Updated",
                             "staff role removal processed.", role.value,
                             "Roles Removed", removed, 0xE74C3C)
    await interaction.followup.send(embed=card)


bot.tree.add_command(settings_group)
bot.tree.add_command(staff_group)


@bot.tree.command(description="Choose animated emojis for bot messages")
@app_commands.describe(judge="Emoji after the judge message",
                       recorder="Emoji after the recorder message",
                       vs="Emoji between team names", room="Emoji beside the room title",
                       trophy="Emoji beside the tournament name",
                       owner_role="Settings card: Owner Role",
                       admin_role="Settings card: Admin Role",
                       staff_role="Settings card: Staff Role",
                       challonge_role="Settings card: Challonge Role",
                       judge_role="Settings card: Judge Role",
                       recorder_role="Settings card: Recorder Role",
                       verified_role="Settings card: Verified Role",
                       match_logs_channel="Settings card: Match Logs Channel",
                       transcript_logs_channel="Settings card: Transcript Logs Channel",
                       closed_category="Settings card: Closed Category",
                       schedule_channel="Settings card: Schedule Channel",
                       results_channel="Settings card: Results Channel",
                       bot_logs_channel="Settings card: Bot Logs Channel",
                       thumbnail_channel="Settings card: Thumbnail Channel",
                       rooms_creating="Emoji beside Creating rooms",
                       rooms_created="Emoji beside Created rooms")
@admin
@admin_only
async def set_emoji(interaction: discord.Interaction, judge: str = None,
                    recorder: str = None, vs: str = None, room: str = None,
                    trophy: str = None, owner_role: str = None,
                    admin_role: str = None, staff_role: str = None,
                    challonge_role: str = None, judge_role: str = None,
                    recorder_role: str = None, verified_role: str = None,
                    match_logs_channel: str = None,
                    transcript_logs_channel: str = None,
                    closed_category: str = None, schedule_channel: str = None,
                    results_channel: str = None, bot_logs_channel: str = None,
                    thumbnail_channel: str = None, rooms_creating: str = None,
                    rooms_created: str = None):
    given = locals()
    keys = ["judge", "recorder", "vs", "room", "trophy", *BOT_FIELDS,
            "rooms_creating", "rooms_created"]
    cfg = settings()
    for key in keys:
        if given[key]:
            cfg[f"emoji_{key}"] = given[key].strip()[:100]
    with open(SFILE, "w") as f:
        json.dump(cfg, f)
    shown = "  ".join(f"{k}: {cfg.get('emoji_' + k, 'default')}" for k in keys)
    await private(interaction, shown[:2000])


class ConfirmDelete(discord.ui.View):
    def __init__(self, name, user_id):
        super().__init__(timeout=60)
        self.name, self.user_id = name, user_id

    @discord.ui.button(label="Yes, delete all rooms", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            return
        self.stop()
        await interaction.response.edit_message(content="🗑️ Deleting...", view=None)
        async with delete_lock, rooms_lock, rooms_lock, rooms_lock:
            data = tload()
            t = data.get(self.name)
            if not t:
                return await done(interaction, "Tournament not found.")
            t["auto"] = False
            gone = 0
            for key, channel_id in list(t["rooms"].items()):
                channel = interaction.guild.get_channel(channel_id)
                try:
                    if channel:
                        await channel.delete()
                        gone += 1
                    del t["rooms"][key]
                except discord.HTTPException:
                    pass
            for channel_id in t.get("closed", []):
                channel = interaction.guild.get_channel(channel_id)
                if channel:
                    try:
                        await channel.delete()
                        gone += 1
                    except discord.HTTPException:
                        pass
            latest = tload()
            latest[self.name].update(auto=False, rooms=t["rooms"])
            tsave(latest)
        await done(interaction, f"Deleted {gone} rooms. Auto rooms is now OFF.")


@bot.tree.command(description="Delete all match rooms of a tournament (owner role)")
@app_commands.autocomplete(tournament_name=pick_tournament)
async def delete_rooms(interaction: discord.Interaction, tournament_name: str):
    owner = settings().get("owner_role")
    if not granted.get() and interaction.user.id != interaction.guild.owner_id and not (
            owner and interaction.user.get_role(owner)):
        return await private(interaction, "Only the owner role can do this.")
    get_t(tournament_name)
    await interaction.response.send_message(
        f"Delete ALL rooms of **{tournament_name}**? This can't be undone.",
        view=ConfirmDelete(tournament_name, interaction.user.id), ephemeral=True)


for group in (tournament, team, room, auto_room):
    bot.tree.add_command(group)


@tasks.loop(minutes=2)
async def auto_rooms_loop():
    guild = bot.get_guild(SERVER_ID)
    for name, t in tload().items():
        if t.get("auto") and guild:
            try:
                await make_open_rooms(guild, name)
            except Exception as e:
                await room_error(guild, f"Auto room error ({name}): {e}")


@auto_rooms_loop.before_loop
async def before_auto_rooms():
    await bot.wait_until_ready()


original_setup = bot.setup_hook


async def setup_with_loop():
    bot.add_dynamic_items(Claim)
    await original_setup()
    auto_rooms_loop.start()
    live_loop.start()


bot.setup_hook = setup_with_loop


# ===================== RESULT, ATTENDANCE, CLOSING =====================
async def save_transcript(channel, t):
    target = channel.guild.get_channel(
        t.get("settings", {}).get("transcript_channel")
        or settings().get("transcript_logs_channel") or 0)
    if not target:
        return False
    lines = []
    async for m in channel.history(limit=None, oldest_first=True):
        parts = [m.clean_content]
        parts += [f"[embed] {e.title or ''} {e.description or ''}" for e in m.embeds]
        parts += [f"[file] {f.url}" for f in m.attachments]
        lines.append(f"[{m.created_at:%d-%m-%Y %H:%M} UTC] {m.author.display_name}: "
                     + " ".join(p for p in parts if p))
    data = io.BytesIO("\n".join(lines).encode("utf-8"))
    await target.send(f"📄 Transcript of **{channel.name}**",
                      file=discord.File(data, f"transcript-{channel.id}.txt"))
    return True


background_tasks = set()


def finished(task):
    background_tasks.discard(task)
    if not task.cancelled() and task.exception():
        print(f"Background task failed: {task.exception()}")


def run_later(job):
    task = asyncio.create_task(job)
    background_tasks.add(task)
    task.add_done_callback(finished)


async def close_room(interaction, channel, t):
    """Save the transcript, lock the players and move the room."""
    saved = await save_transcript(channel, t)
    data = load()
    for d in data.values():
        if d["channel"] == channel.id:
            d["done"] = True
    save(data)
    cfg = t.get("settings", {})
    ids_to_try = [cfg.get("closed_ticket_category"), cfg.get("close_ticket_category_2"),
                  settings().get("closed_category")]
    options = [channel.guild.get_channel(i) for i in ids_to_try if i]
    category = next((c for c in options if c and len(c.channels) < 50), None)
    helpers = {cfg.get("helper_role"), settings().get("server_helper_role")}
    admins_ids = {cfg.get("admin_role"), settings().get("admin_role")}
    guild = channel.guild
    hidden = discord.PermissionOverwrite(view_channel=False)
    allowed = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                          read_message_history=True)
    overwrites = {guild.default_role: hidden, guild.me: allowed}
    for role_id in (helpers | admins_ids) - {None}:
        role = guild.get_role(role_id)
        if role:
            overwrites[role] = allowed
    removed = read_json("closed.json")
    old_members = [t_id.id for t_id in channel.overwrites
                   if not isinstance(t_id, discord.Role) and t_id.id != guild.me.id]
    if old_members:
        removed[str(channel.id)] = old_members
        write_json("closed.json", removed)
    changes = {"overwrites": overwrites}
    if category:
        changes["category"] = category
    await channel.edit(**changes)
    set_closed(channel.id, True)
    card = discord.Embed(title="🔒 Channel Closed Successfully", color=0xFFFFFF)
    card.description = (
        ("Moved to the closed category.\n" if category else
         "No closed category with space, so it stays here.\n")
        + ("Transcript saved.\n" if saved else "No transcript channel set.\n")
        + f"**Staff Responsible:** {interaction.user.mention}")
    await channel.send(embed=card)
    # renaming can be slowed by Discord, so do it in the background
    task = asyncio.create_task(channel.edit(name=f"✅{channel.name.lstrip('🟠🟢🔴✅')}"[:100]))
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


def channel_schedule(channel_id):
    found = [d for d in load().values() if d["channel"] == channel_id]
    if not found:
        raise ValueError("No schedule in this channel. Use this in a scheduled match room.")
    return found[-1]


def is_staff(user, d):
    if granted.get():
        return True
    cfg = settings()
    roles = [cfg.get(k) for k in ("judge_role", "recorder_role", "admin_role", "staff_role")]
    return (user.guild_permissions.administrator or user.id in (d["judge"], d["recorder"])
            or any(r and user.get_role(r) for r in roles))


def gif(key, default=""):
    """A GIF emoji set with /set_gif. Several saved means a random one each time."""
    choices = emoji(key, "").split()
    return random.choice(choices) if choices else default


def match_card(d, title, score1, score2, color):
    teams = d.get("teams") or d["name"].split(" vs ", 1)
    now = discord.utils.utcnow()
    stage = d.get("stage", "").replace("  •  ", "\n")
    won, lost = gif("winner", "🏆"), gif("loser")
    first = f"{won if score1 > score2 else lost} ".lstrip()
    second = f"{won if score2 > score1 else lost} ".lstrip()
    text = (f"**Result UTC Time:** {now:%d-%m-%Y %H:%M} UTC\n"
            f"**Result Local Time:** {discord.utils.format_dt(now, 'F')}\n\n"
            f"🏆 **Tournament:** {d.get('tour', 'Match')}\n{stage}\n\n"
            f"#️⃣ **Channel:** <#{d['channel']}>\n\n"
            f"**Captain 1:** <@{d['c1']}>\n**Captain 2:** <@{d['c2']}>\n\n"
            "__**Staffs:**__\n"
            + "👨‍⚖️ **Judge:** " + (f"<@{d['judge']}>" if d['judge'] else "None") + "\n"
            + "🎥 **Recorder:** " + (f"<@{d['recorder']}>" if d['recorder'] else "None") + "\n\n"
            + "__**Results:**__\n"
            f"{first}**{teams[0]}** `{score1}` 🆚 `{score2}` {second}**{teams[1]}**")
    return discord.Embed(title=title, description=text, color=color), teams


@bot.tree.command(description="Declare the result of this match")
async def result(interaction: discord.Interaction,
                 score1: app_commands.Range[int, 0, 999],
                 score2: app_commands.Range[int, 0, 999],
                 remarks: app_commands.Range[str, 1, 500] = None,
                 image1: discord.Attachment = None,
                 image2: discord.Attachment = None,
                 image3: discord.Attachment = None,
                 image4: discord.Attachment = None,
                 image5: discord.Attachment = None,
                 image6: discord.Attachment = None,
                 image7: discord.Attachment = None,
                 image8: discord.Attachment = None,
                 image9: discord.Attachment = None,
                 image10: discord.Attachment = None):
    given = locals()
    pictures = [given[f"image{i}"] for i in range(1, 11) if given[f"image{i}"]]
    d = channel_schedule(interaction.channel_id)
    if not is_staff(interaction.user, d):
        return await private(interaction, "Only match staff can do this.")
    if score1 == score2:
        return await private(interaction, "Scores cannot be equal.")
    if any(not (p.content_type or "").startswith("image/") for p in pictures):
        return await private(interaction, "Only image files can be attached.")
    await interaction.response.defer()
    saved = [(f"{n}_{p.filename}", await p.read()) for n, p in enumerate(pictures, 1)]

    def screenshots():
        return [discord.File(io.BytesIO(data), name) for name, data in saved]
    teams = d.get("teams") or d["name"].split(" vs ", 1)
    card, _ = match_card(d, f"🏆 {teams[0]} VS {teams[1]}", score1, score2, 0x2AFF00)
    if remarks:
        card.description += f"\n\n**Remarks:** {remarks}"
    card.set_image(url="attachment://match.png")
    card.set_footer(text=f"Uploaded by {interaction.user.display_name}")
    text = f"🏆 Match Complete!\n<@{d['c1']}> <@{d['c2']}>"
    wanted = None
    for t in tload().values():
        if d["channel"] in t["rooms"].values():
            wanted = t.get("settings", {}).get("result_channel")
    target = interaction.guild.get_channel(wanted or settings().get("results_channel") or 0)
    target_is_set = target is not None
    set_links_field(card, records_load().get(record_key(d), {}).get("link"))
    posted = await interaction.followup.send(text, embed=card, file=await banner_for(d),
                                             wait=True)
    room_post = posted
    if saved and not target_is_set:
        await interaction.followup.send(
            "Screenshots not posted: set the results channel first.", ephemeral=True)
    if target and target.id != interaction.channel_id:
        posted = await target.send(text, embed=card, file=await banner_for(d))
    if target:
        data = load()
        for item in data.values():
            if record_key(item) == record_key(d):
                item["result_message"] = [target.id, posted.id]
                item["room_result"] = [interaction.channel_id, room_post.id]
        save(data)
    if target and saved:
        shots = await target.send("📸 Match screenshots", files=screenshots())
        data = load()
        for item in data.values():
            if record_key(item) == record_key(d):
                item["result_shots"] = [target.id, shots.id]
        save(data)


attendance = app_commands.Group(name="attendance", description="Staff attendance")


@attendance.command(name="mark", description="Record staff work and the match score")
@app_commands.describe(default_win="Winner if the other team did not join")
@app_commands.choices(default_win=[app_commands.Choice(name="Team 1 (first name)", value=1),
                                   app_commands.Choice(name="Team 2 (second name)", value=2)])
async def attendance_mark(interaction: discord.Interaction,
                          score1: app_commands.Range[int, 0, 999] = None,
                          score2: app_commands.Range[int, 0, 999] = None,
                          judge: discord.Member = None,
                          recorder: discord.Member = None,
                          default_win: app_commands.Choice[int] = None):
    d = channel_schedule(interaction.channel_id)
    if not is_staff(interaction.user, d):
        return await private(interaction, "Only match staff can do this.")
    if not default_win and (score1 is None or score2 is None):
        return await private(interaction, "Enter both scores, or choose default_win.")
    target_id = None
    for t in tload().values():
        if d["channel"] in t["rooms"].values():
            target_id = t.get("settings", {}).get("attendance_channel")
    target = interaction.guild.get_channel(target_id or 0)
    if not target:
        return await private(interaction, "Set attendance_channel with /tournament edit.")
    # the people who really worked the match
    previous = (d["judge"], d["recorder"])
    if judge:
        d["judge"] = judge.id
    if recorder:
        d["recorder"] = recorder.id
    if not d["judge"] or not d["recorder"]:
        return await private(interaction, "Choose the judge and the recorder.")
    await interaction.response.defer()
    data = load()
    for item in data.values():
        if item["channel"] == d["channel"] and item["time"] == d["time"]:
            item.update(judge=d["judge"], recorder=d["recorder"])
    save(data)
    await add_staff(interaction.guild, d, previous)
    if default_win:
        score1, score2 = score1 or 0, score2 or 0
    card, teams = match_card(d, "📋 Staff Attendance", score1, score2, 0x3498DB)
    if default_win:
        winner = teams[default_win.value - 1]
        card.description = card.description.split("__**Results:**__")[0]
        card.description += (f"__**Results:**__\n{gif('winner', '🏆')} **{winner}** wins by default\n"
                             f"{gif('loser')} {teams[2 - default_win.value]} did not join.".replace("\n ", "\n"))
    card.set_footer(text=f"Marked by {interaction.user.display_name}")
    await target.send(embed=card)
    tour = d.get("tour") or next((n for n, t in tload().items()
                                  if d["channel"] in t["rooms"].values()), "Other")
    records = records_load()
    key = f"{d['channel']}-{int(datetime.fromisoformat(d['time']).timestamp())}"
    records[key] = {
        "match": f"{teams[0]} vs {teams[1]}", "tour": tour, "stage": d.get("stage"),
        "judge": d["judge"], "recorder": d["recorder"],
        "score": f"{score1}-{score2}",
        "default_win": teams[default_win.value - 1] if default_win else None,
        "date": f"{discord.utils.utcnow():%d-%m-%Y}",
        "link": records.get(key, {}).get("link"),
    }
    records_save(records)
    await interaction.followup.send(
        f"✅ Attendance recorded for **{teams[0]} vs {teams[1]}**.")


# ----- attendance records, links and work -----
RFILE, PFILE = "attendance.json", "pay.json"


def read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def write_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=1)


def records_load():
    return read_json(RFILE)


def records_save(data):
    write_json(RFILE, data)


def is_admin(user):
    if granted.get():
        return True
    owner = settings().get("owner_role")
    return user.guild_permissions.administrator or bool(owner and user.get_role(owner))


def can_edit(user, record):
    if granted.get():
        return True
    return is_admin(user) or user.id in (record["judge"], record["recorder"])


async def pick_record(interaction: discord.Interaction, current: str):
    found = [app_commands.Choice(name=f"{r['match']} ({r['date']})"[:100], value=k)
             for k, r in records_load().items()
             if current.lower() in r["match"].lower()]
    return found[-25:]


def get_record(key):
    records = records_load()
    if key not in records:
        raise ValueError("Record not found. Pick it from the list.")
    return records, records[key]


def work_stats(user_id, tour=None):
    """Count a person's matches by role, links and default wins."""
    stats = dict(judge=0, recorder=0, both=0, uploaded=0, remaining=0, default=0,
                 by_tour={})
    for r in records_load().values():
        is_j, is_r = r["judge"] == user_id, r["recorder"] == user_id
        if not (is_j or is_r) or (tour and r["tour"] != tour):
            continue
        role = "both" if is_j and is_r else "judge" if is_j else "recorder"
        stats[role] += 1
        counts = stats["by_tour"].setdefault(r["tour"], dict(judge=0, recorder=0, both=0))
        counts[role] += 1
        if r["default_win"]:
            stats["default"] += 1
        elif is_r:
            stats["uploaded" if r["link"] else "remaining"] += 1
    return stats


def salary(stats, currency):
    """Pay per role, using tournament rates first and then the default rates."""
    rates = read_json(PFILE)
    totals = dict(judge=0, recorder=0, both=0)
    for tour, counts in stats["by_tour"].items():
        rate = {**rates.get("*", {}), **rates.get(tour, {})}
        for role in totals:
            totals[role] += counts[role] * rate.get(f"{role}_{currency}", 0)
    return totals


class WorkCard(discord.ui.LayoutView):
    def __init__(self, user, tour, currency="gold"):
        super().__init__(timeout=300)
        self.user, self.tour, self.currency = user, tour, currency
        self.draw()

    def draw(self):
        ui = discord.ui
        self.clear_items()
        stats = work_stats(self.user.id, self.tour)
        gold = self.currency == "gold"
        unit, icon = ("Gold", "🧈") if gold else ("AC", "🔷")
        pay = salary(stats, self.currency)
        show = lambda n: f"{round(n, 2):g}"
        button = ui.Button(label="Convert to AC" if gold else "Show Gold",
                           emoji="🔷" if gold else "🧈",
                           style=discord.ButtonStyle.primary if gold
                           else discord.ButtonStyle.secondary)

        async def flip(interaction: discord.Interaction):
            self.currency = "ac" if gold else "gold"
            self.draw()
            await interaction.response.edit_message(view=self)

        button.callback = flip
        box = ui.Container(accent_colour=discord.Colour(0xFFD500 if gold else 0x1E90FF))
        box.add_item(ui.TextDisplay(
            f"# 📊 {self.user.name}\n🏆 {self.tour or 'All tournaments'}"))
        box.add_item(ui.Section(
            f"### {icon} {show(sum(pay.values()))} {unit}\n"
            f"👨‍⚖️ **Judge:** {show(pay['judge'])} {icon}\n"
            f"🎥 **Recorder:** {show(pay['recorder'])} {icon}\n"
            f"🎬 **Both Roles:** {show(pay['both'])} {icon}", accessory=button))
        total = stats["judge"] + stats["recorder"] + stats["both"]
        box.add_item(ui.TextDisplay(
            f"👨‍⚖️ **Judge:** `{stats['judge']}`\n"
            f"🎥 **Recorder:** `{stats['recorder']}`\n"
            f"🎬 **Both Roles:** `{stats['both']}`\n"
            f"💸 **Total Work:** `{total}`\n"
            f"🔗 **Links Uploaded:** `{stats['uploaded']}`\n"
            f"📎 **Links Remaining:** `{stats['remaining']}`\n"
            f"🥀 **Default Wins:** `{stats['default']}`\n"
            "-# Salary is estimated and may change after work validation."))
        self.add_item(box)


@bot.tree.command(description="View a user's work count and salary")
@app_commands.autocomplete(tournament_name=pick_tournament)
async def work(interaction: discord.Interaction, user: discord.Member = None,
               tournament_name: str = None):
    await interaction.response.send_message(
        view=WorkCard(user or interaction.user, tournament_name))


Money = app_commands.Range[float, 0, 1000000]


@bot.tree.command(description="Set the pay per match in gold and AC")
@app_commands.autocomplete(tournament_name=pick_tournament)
@app_commands.describe(tournament_name="Leave empty to set the default pay")
@admin
@admin_only
async def set_work(interaction: discord.Interaction,
                   judge_gold: Money = None, judge_ac: Money = None,
                   recorder_gold: Money = None, recorder_ac: Money = None,
                   both_gold: Money = None, both_ac: Money = None,
                   tournament_name: str = None):
    given = locals()
    rates = read_json(PFILE)
    rate = rates.setdefault(tournament_name or "*", {})
    for field in ("judge_gold", "judge_ac", "recorder_gold", "recorder_ac",
                  "both_gold", "both_ac"):
        if given[field] is not None:
            rate[field] = given[field]
    write_json(PFILE, rates)
    lines = "\n".join(f"{k.replace('_', ' ').title()}: {v:g}" for k, v in rate.items())
    await private(interaction, f"💰 Pay for {tournament_name or 'all tournaments'}\n"
                               f"{lines or 'Nothing set yet.'}")


@attendance.command(name="delete", description="Remove an attendance record")
@app_commands.autocomplete(record=pick_record)
async def attendance_delete(interaction: discord.Interaction, record: str):
    if not is_admin(interaction.user):
        return await private(interaction, "Only admins can delete records.")
    records, item = get_record(record)
    del records[record]
    records_save(records)
    await private(interaction, f"🗑️ Removed the record for {item['match']}.")


get_group = app_commands.Group(name="get", description="View records")


@get_group.command(name="attendance", description="View a user's attendance records")
async def get_attendance(interaction: discord.Interaction, user: discord.Member = None):
    user = user or interaction.user
    lines = []
    for r in records_load().values():
        roles = [name for name, key in (("Judge", "judge"), ("Recorder", "recorder"))
                 if r[key] == user.id]
        if roles:
            lines.append(f"{r['date']} • **{r['match']}** `{r['score']}` • "
                         f"{' + '.join(roles)}")
    card = discord.Embed(title=f"📋 Attendance: {user.display_name}", color=0x3498DB,
                         description="\n".join(lines[-30:]) or "No records yet.")
    card.set_footer(text=f"Total: {len(lines)}")
    await interaction.response.send_message(embed=card)


@get_group.command(name="sheet", description="Export attendance and work statistics")
@app_commands.autocomplete(tournament_name=pick_tournament)
async def get_sheet(interaction: discord.Interaction, tournament_name: str = None):
    if not is_admin(interaction.user):
        return await private(interaction, "Only admins can export the sheet.")
    await interaction.response.defer(ephemeral=True)
    records = [r for r in records_load().values()
               if not tournament_name or r["tour"] == tournament_name]
    names = {}
    for user_id in {r[k] for r in records for k in ("judge", "recorder")}:
        try:
            name = (await interaction.guild.fetch_member(user_id)).display_name
        except discord.HTTPException:
            name = str(user_id)
        # stop spreadsheet apps reading a name as a formula
        names[user_id] = "'" + name if name[:1] in "=+-@" else name
    out = io.StringIO()
    sheet = csv.writer(out)
    sheet.writerow(["Staff", "Judge", "Recorder", "Both", "Total", "Links", "Missing",
                    "Default wins", "Gold", "AC"])
    for user_id, name in names.items():
        st = work_stats(user_id, tournament_name)
        sheet.writerow([name, st["judge"], st["recorder"], st["both"],
                        st["judge"] + st["recorder"] + st["both"], st["uploaded"],
                        st["remaining"], st["default"],
                        sum(salary(st, "gold").values()),
                        sum(salary(st, "ac").values())])
    sheet.writerow([])
    sheet.writerow(["Date", "Tournament", "Match", "Score", "Judge", "Recorder",
                    "Default win", "Link"])
    for r in records:
        sheet.writerow([r["date"], r["tour"], r["match"], r["score"], names[r["judge"]],
                        names[r["recorder"]], r["default_win"] or "", r["link"] or ""])
    data = io.BytesIO(out.getvalue().encode("utf-8-sig"))
    await interaction.followup.send(file=discord.File(data, "work-sheet.csv"),
                                    ephemeral=True)


link_group = app_commands.Group(name="link", description="Recording links")


async def pick_link_tournament(interaction: discord.Interaction, current: str):
    names = sorted({r["tour"] for r in records_load().values()} | set(tload()))
    return [app_commands.Choice(name=n[:100], value=n)
            for n in names if current.lower() in n.lower()][:25]


def link_choices(current, has_link, tour=None):
    found = [app_commands.Choice(name=f"{r['match']} ({r['date']})"[:100], value=k)
             for k, r in records_load().items()
             if bool(r["link"]) == has_link and not (r["default_win"] and not has_link)
             and (tour is None or r["tour"] == tour)
             and current.lower() in r["match"].lower()]
    return found[-25:]


async def pick_unlinked(interaction: discord.Interaction, current: str):
    tour = interaction.namespace.tournament_name
    return link_choices(current, False, tour) if tour else []


async def pick_linked(interaction: discord.Interaction, current: str):
    return link_choices(current, True)


async def post_links(guild, item, key):
    """Send the links to the results channel when there is no post to edit."""
    t = tload().get(item["tour"], {})
    channel = guild.get_channel(t.get("settings", {}).get("result_channel")
                                or settings().get("results_channel") or 0)
    if not channel:
        return None
    card = discord.Embed(title=f"🎬 {item['match']}", color=0x2AFF00,
                         description=f"🏆 **Tournament:** {item['tour']}")
    set_links_field(card, item["link"])
    try:
        message = await channel.send(embed=card)
    except discord.HTTPException:
        return None
    return message.jump_url


@link_group.command(name="add", description="Attach recording links to a match")
@app_commands.autocomplete(tournament_name=pick_link_tournament, match=pick_unlinked)
async def link_add(interaction: discord.Interaction, tournament_name: str, match: str,
                   link1: str, link2: str = None, link3: str = None):
    records, item = get_record(match)
    if item["tour"] != tournament_name:
        return await private(interaction, "That match isn't in this tournament.")
    if item["link"]:
        return await private(interaction, "This match already has links. "
                             "Use /link delete first to replace them.")
    if not can_edit(interaction.user, item):
        return await private(interaction, "Only this match's staff can do this.")
    urls = " ".join(x for x in (link1, link2, link3) if x).split()
    if len(urls) > 5 or any(
            not u.startswith(("https://", "http://")) or len(u) > 180
            or "<" in u or ">" in u for u in urls):
        return await private(interaction, "Use up to 5 full links starting with https://")
    await interaction.response.defer()
    item["link"] = " ".join(urls)
    records_save(records)
    jump = (await update_result_links(interaction.guild, match, item["link"])
            or await post_links(interaction.guild, item, match))
    channel_id = int(match.split("-")[0])
    match_id = next((k for t in tload().values() for k, v in t["rooms"].items()
                     if v == channel_id), None)
    number = f" (ID: {match_id})" if match_id else ""
    card = discord.Embed(title="🔗 Recording Link Added", color=0x2AFF00)
    card.description = (
        f"🏆 **Tournament:** {item['tour']}\n"
        f"🆚 **Match:** {item['match']}{number}\n"
        f"🔗 **Link:** {link_text(item['link'])}\n"
        + (f"📊 **Result post:** [View in results channel]({jump})" if jump else
           "📊 Not posted: set the results channel and check the bot can send there."))
    card.set_footer(text=f"Updated by {interaction.user.name}")
    await interaction.followup.send(embed=card)


@link_group.command(name="delete", description="Remove a recording link from a match")
@app_commands.autocomplete(match=pick_linked)
async def link_delete(interaction: discord.Interaction, match: str):
    records, item = get_record(match)
    if not can_edit(interaction.user, item):
        return await private(interaction, "Only this match's staff can do this.")
    await interaction.response.defer(ephemeral=True)
    item["link"] = None
    records_save(records)
    await update_result_links(interaction.guild, match, None)
    await interaction.followup.send(f"Link removed for {item['match']}.", ephemeral=True)


@link_group.command(name="missing", description="List matches that still need links")
@app_commands.autocomplete(tournament_name=pick_link_tournament)
async def link_missing(interaction: discord.Interaction, tournament_name: str):
    lines = [f"• **{r['match']}** ({r['date']}) <@{r['recorder']}>"
             for r in records_load().values()
             if r["tour"] == tournament_name and not r["link"] and not r["default_win"]]
    card = discord.Embed(title="📎 Missing Links", color=0xE67E22,
                         description=f"🏆 **Tournament:** {tournament_name}\n\n"
                         + ("\n".join(lines[-30:]) or "All links are added."))
    card.set_footer(text=f"Missing: {len(lines)}")
    await interaction.response.send_message(embed=card)


bot.tree.add_command(get_group)
bot.tree.add_command(link_group)
bot.tree.add_command(attendance)


# ----- schedule show, unassigned, resign and result delete -----
schedule_group = app_commands.Group(name="schedule", description="Match schedules")


@schedule_group.command(name="show", description="Show scheduled matches")
async def schedule_show(interaction: discord.Interaction):
    found = sorted((d for d in load().values() if not d.get("done")),
                   key=lambda d: datetime.fromisoformat(d["time"]))
    lines = []
    for d in found:
        when = datetime.fromisoformat(d["time"])
        judge = f"<@{d['judge']}>" if d["judge"] else "Open"
        recorder = f"<@{d['recorder']}>" if d["recorder"] else "Open"
        lines.append(f"**{d['name']}** • <#{d['channel']}>\n"
                     f"{discord.utils.format_dt(when, 'f')} • ⚖️ {judge} • 🎥 {recorder}")
    card = discord.Embed(title="🗓️ Scheduled Matches", color=0xF5B700,
                         description="\n\n".join(lines[:15]) or "No matches scheduled.")
    card.set_footer(text=f"Total: {len(lines)}")
    await interaction.response.send_message(embed=card)


@schedule_group.command(name="unassigned", description="Match rooms with no staff assigned")
async def schedule_unassigned(interaction: discord.Interaction):
    await interaction.response.defer()
    found = sorted(((k, d) for k, d in load().items()
                    if not d.get("done") and not (d["judge"] and d["recorder"])),
                   key=lambda item: datetime.fromisoformat(item[1]["time"]))
    board = interaction.guild.get_channel(settings().get("schedule_channel", 0))
    lines, view = [], discord.ui.View()
    for key, d in found:
        if len(lines) == 20 or not interaction.guild.get_channel(d["channel"]):
            continue
        # make the post with the Take buttons if this schedule has none
        if not d.get("staff_message") and board:
            try:
                d.setdefault("key", key)
                post = await board.send(embed=schedule_embed(d), file=await banner_for(d),
                                        view=claim_view(d))
                data = load()
                data[key].update(staff_channel=board.id, staff_message=post.id, key=key)
                save(data)
                d.update(staff_channel=board.id, staff_message=post.id)
            except discord.HTTPException as e:
                print(f"Could not post schedule: {e}")
        if not d["judge"] and not d["recorder"]:
            needed = "Judge + Recorder"
        else:
            needed = "Judge" if not d["judge"] else "Recorder"
        number = len(lines) + 1
        when = datetime.fromisoformat(d["time"])
        line = (f"**{number}. {d['name']}**\n{discord.utils.format_dt(when, 'f')} "
                f"• Open: **{needed}**")
        if d.get("staff_message"):
            url = (f"https://discord.com/channels/{interaction.guild_id}/"
                   f"{d['staff_channel']}/{d['staff_message']}")
            line += f" • [Go to schedule]({url})"
            view.add_item(discord.ui.Button(label=f"{number}. {needed}"[:80], url=url))
        lines.append(line)
    text = "\n\n".join(lines) or "Every match has its staff."
    if lines and not board:
        text += "\n\nSet schedule_channel with /settings edit to get Take posts."
    card = discord.Embed(title="🧑‍⚖️ Matches Needing Staff", color=0xE67E22,
                         description=text[:4000])
    card.set_footer(text=f"Open matches: {len(lines)}")
    if view.children:
        await interaction.followup.send(embed=card, view=view)
    else:
        await interaction.followup.send(embed=card)


async def pick_my_match(interaction: discord.Interaction, current: str):
    user_id = interaction.user.id
    found = []
    for key, d in load().items():
        if not d.get("done") and user_id in (d["judge"], d["recorder"]):
            when = datetime.fromisoformat(d["time"])
            label = f"{d['name']} - {when:%d %b %H:%M} UTC"
            if current.lower() in label.lower():
                found.append(app_commands.Choice(name=label[:100], value=key))
    return found[:25]


@schedule_group.command(name="resign", description="Resign from your staff job in a match")
@app_commands.autocomplete(match=pick_my_match)
@app_commands.choices(role=[app_commands.Choice(name=n, value=v) for n, v in
                            (("Judge", "judge"), ("Recorder", "recorder"),
                             ("Both", "both"))])
async def schedule_resign(interaction: discord.Interaction,
                          role: app_commands.Choice[str], match: str = None):
    data = load()
    if match is None:
        match = next((k for k, d in data.items()
                      if d["channel"] == interaction.channel_id and not d.get("done")), None)
    d = data.get(match)
    if not d or d.get("done"):
        return await private(interaction, "Pick one of your matches from the list.")
    user_id = interaction.user.id
    wanted = ("judge", "recorder") if role.value == "both" else (role.value,)
    jobs = [job for job in wanted if d[job] == user_id]
    if not jobs:
        return await private(interaction, "You don't hold that job in this match.")
    previous = (d["judge"], d["recorder"])
    for job in jobs:
        d[job] = None
    save(data)
    await interaction.response.defer(ephemeral=True)
    # removes room access only if they have no job left in this match
    await add_staff(interaction.guild, d, previous)
    await sync_message(interaction.guild, d)
    await sync_event(interaction.guild, d)
    staff = interaction.guild.get_channel(settings().get("schedule_channel", 0))
    if not d.get("staff_message") and staff:
        post = await staff.send(embed=schedule_embed(d), file=await banner_for(d),
                                view=claim_view(d))
        d.update(staff_channel=staff.id, staff_message=post.id)
    data = load()
    data[match].update({k: d.get(k) for k in
                        ("event", "message", "staff_channel", "staff_message")})
    save(data)
    title = " and ".join(job.title() for job in jobs)
    staff = interaction.guild.get_channel(d.get("staff_channel") or 0) or staff
    if staff:
        roles = [settings().get(f"{job}_role") for job in jobs]
        pings = " ".join(f"<@&{r}>" for r in roles if r)
        await staff.send(f"📢 {pings} **{title}** is open again for **{d['name']}**. "
                         "Use the Take button on its schedule post.")
    room_channel = interaction.guild.get_channel(d["channel"])
    if room_channel:
        await room_channel.send(
            f"↩️ {interaction.user.mention} resigned as **{title}** for this match.")
    await interaction.followup.send(f"You resigned as {title}.", ephemeral=True)


bot.tree.add_command(schedule_group)


@bot.tree.command(description="Delete the result posted for this match")
async def result_delete(interaction: discord.Interaction):
    d = channel_schedule(interaction.channel_id)
    if not is_staff(interaction.user, d):
        return await private(interaction, "Only match staff can do this.")
    await interaction.response.defer(ephemeral=True)
    removed = 0
    for field in ("result_message", "room_result", "result_shots"):
        if not d.get(field):
            continue
        channel_id, message_id = d[field]
        try:
            channel = await interaction.guild.fetch_channel(channel_id)
            await (await channel.fetch_message(message_id)).delete()
            removed += 1
        except discord.NotFound:
            pass
    data = load()
    for item in data.values():
        if record_key(item) == record_key(d):
            for field in ("result_message", "room_result", "result_shots"):
                item.pop(field, None)
    save(data)
    await interaction.followup.send(
        f"🗑️ Deleted {removed} result messages. Challonge is not changed; "
        "use /correct_bracket for that.", ephemeral=True)


# ===================== MOD COMMANDS =====================
class AdminGroup(app_commands.Group):
    async def interaction_check(self, interaction: discord.Interaction):
        return interaction.user.guild_permissions.administrator


def mod_root(name, description):
    return AdminGroup(name=name, description=description, default_permissions=admins)


def mod_sub(name, parent):
    return AdminGroup(name=name, description=f"{name.title()} commands", parent=parent)


class Confirm(discord.ui.View):
    """Ask before doing something that can't be undone."""

    def __init__(self, user_id, action):
        super().__init__(timeout=60)
        self.user_id, self.action = user_id, action

    @discord.ui.button(label="Yes, do it", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            return
        self.stop()
        await interaction.response.edit_message(content="⏳ Working...", view=None)
        try:
            text = await self.action()
        except discord.HTTPException as e:
            text = f"Failed: {e}"
        try:
            await interaction.edit_original_response(content=text)
        except discord.HTTPException:
            pass


async def confirm(interaction, question, action):
    await interaction.response.send_message(
        f"⚠️ {question} This can't be undone.",
        view=Confirm(interaction.user.id, action), ephemeral=True)


def above(user, other_top_role):
    return user.id == user.guild.owner_id or user.top_role > other_top_role


def check_role(interaction, role):
    if role.is_default() or role.managed or role >= interaction.guild.me.top_role:
        raise ValueError("I can't manage that role. Move my role above it.")
    if not above(interaction.user, role):
        raise ValueError("That role isn't below your highest role.")


def check_member(interaction, member):
    if member.id != interaction.user.id and not above(interaction.user, member.top_role):
        raise ValueError("That member isn't below your highest role.")


# ----- category monitor -----
MFILE = "monitor.json"
cm_group = mod_root("categorymonitor", "Category monitoring")


@cm_group.command(name="set", description="Alert when a category gets full")
async def cm_set(interaction: discord.Interaction, category: discord.CategoryChannel,
                 alert_channel: discord.TextChannel,
                 limit: app_commands.Range[int, 1, 50] = 45):
    data = read_json(MFILE)
    data[str(category.id)] = {"channel": alert_channel.id, "limit": limit,
                              "alerted": False}
    write_json(MFILE, data)
    await private(interaction, f"Watching {category.name}: alert at {limit} channels.")


@cm_group.command(name="remove", description="Remove category monitoring")
async def cm_remove(interaction: discord.Interaction, category: discord.CategoryChannel):
    data = read_json(MFILE)
    found = data.pop(str(category.id), None)
    write_json(MFILE, data)
    await private(interaction, "Removed." if found else "That category isn't watched.")


@cm_group.command(name="view", description="View category monitoring settings")
async def cm_view(interaction: discord.Interaction):
    lines = []
    for key, m in read_json(MFILE).items():
        category = interaction.guild.get_channel(int(key))
        if category:
            lines.append(f"**{category.name}**: {len(category.channels)}/{m['limit']}"
                         f" • alerts in <#{m['channel']}>")
    await private(interaction, "\n".join(lines) or "Nothing is being watched.")


# ----- channel -----
LFILE = "locks.json"
channel_group = mod_root("channel", "Channel tools")


@channel_group.command(name="lock", description="Stop members sending messages")
async def channel_lock(interaction: discord.Interaction,
                       channel: discord.TextChannel = None):
    channel = channel or interaction.channel
    locks = read_json(LFILE)
    if str(channel.id) in locks:
        return await private(interaction, "Already locked.")
    await interaction.response.defer()
    saved = []
    targets = dict(channel.overwrites)
    targets.setdefault(interaction.guild.default_role, discord.PermissionOverwrite())
    for target, perms in targets.items():
        if target == interaction.guild.me:
            continue
        kind = "role" if isinstance(target, discord.Role) else "member"
        saved.append([kind, target.id, perms.send_messages])
        perms.send_messages = False
    locks[str(channel.id)] = saved
    write_json(LFILE, locks)
    await channel.edit(overwrites=targets)
    await interaction.followup.send(f"🔒 {channel.mention} is locked.")


@channel_group.command(name="unlock", description="Allow members to send messages again")
async def channel_unlock(interaction: discord.Interaction,
                         channel: discord.TextChannel = None):
    channel = channel or interaction.channel
    await interaction.response.defer()
    locks = read_json(LFILE)
    targets = dict(channel.overwrites)
    saved = locks.pop(str(channel.id), None)
    if saved is None:
        saved = [["role", interaction.guild.default_role.id, None]]
    for kind, target_id, value in saved:
        for target, perms in targets.items():
            if target.id == target_id:
                perms.send_messages = value
    await channel.edit(overwrites=targets)
    write_json(LFILE, locks)
    await interaction.followup.send(f"🔓 {channel.mention} is unlocked.")


@channel_group.command(name="slowmode", description="Set slowmode (0 turns it off)")
async def channel_slowmode(interaction: discord.Interaction,
                           seconds: app_commands.Range[int, 0, 21600],
                           channel: discord.TextChannel = None):
    channel = channel or interaction.channel
    await channel.edit(slowmode_delay=seconds)
    await private(interaction, f"Slowmode in {channel.mention}: {seconds}s")


@channel_group.command(name="transcript", description="Generate a channel transcript")
async def channel_transcript(interaction: discord.Interaction,
                             channel: discord.TextChannel = None):
    channel = channel or interaction.channel
    await interaction.response.defer(ephemeral=True)
    lines = []
    async for m in channel.history(limit=5000):
        parts = [m.clean_content]
        parts += [f"[embed] {e.title or ''} {e.description or ''}" for e in m.embeds]
        parts += [f"[file] {f.url}" for f in m.attachments]
        lines.append(f"[{m.created_at:%d-%m-%Y %H:%M} UTC] {m.author.display_name}: "
                     + " ".join(p for p in parts if p))
    data = io.BytesIO("\n".join(reversed(lines)).encode("utf-8"))
    await interaction.followup.send(
        file=discord.File(data, f"transcript-{channel.id}.txt"), ephemeral=True)


# ----- clear, clone, embed -----
clear_group = mod_root("clear", "Clear things")


@clear_group.command(name="category", description="Delete all channels in a category")
async def clear_category(interaction: discord.Interaction,
                         category: discord.CategoryChannel):
    async def action():
        count = 0
        for ch in list(category.channels):
            if ch.id != interaction.channel_id:
                await ch.delete(reason=f"Cleared by {interaction.user}")
                count += 1
        return f"Deleted {count} channels."

    await confirm(interaction, f"Delete all {len(category.channels)} channels in "
                  f"**{category.name}**?", action)


@bot.tree.command(description="Clone the current channel")
@admin
@admin_only
async def clone(interaction: discord.Interaction, name: str = None):
    await interaction.response.defer(ephemeral=True)
    copy = await interaction.channel.clone(name=name or interaction.channel.name)
    await interaction.followup.send(f"Cloned: {copy.mention}", ephemeral=True)


color_choices = [app_commands.Choice(name=n, value=v) for n, v in COLORS.items()]


@bot.tree.command(name="embed", description="Create and send a custom embed")
@app_commands.choices(color=color_choices)
@app_commands.describe(description="Type \\n for a new line")
@admin
@admin_only
async def embed_command(interaction: discord.Interaction, title: str, description: str,
                        channel: discord.TextChannel = None,
                        color: app_commands.Choice[int] = None, image_url: str = None):
    card = discord.Embed(title=title[:256],
                         description=description.replace("\\n", "\n")[:4000],
                         color=color.value if color else 0x3498DB)
    if image_url:
        card.set_image(url=image_url)
    await (channel or interaction.channel).send(embed=card)
    await private(interaction, "Embed sent.")


# ----- nickname -----
nick_group = mod_root("nickname", "Nicknames")


@nick_group.command(name="set", description="Change a member's nickname")
async def nick_set(interaction: discord.Interaction, member: discord.Member,
                   nickname: app_commands.Range[str, 1, 32]):
    check_member(interaction, member)
    await member.edit(nick=nickname)
    await private(interaction, f"Nickname set for {member.mention}.")


@nick_group.command(name="reset", description="Reset one member's nickname")
async def nick_reset(interaction: discord.Interaction, member: discord.Member):
    check_member(interaction, member)
    await member.edit(nick=None)
    await private(interaction, f"Nickname reset for {member.mention}.")


@nick_group.command(name="reset-all", description="Reset all nicknames in the server")
async def nick_reset_all(interaction: discord.Interaction):
    async def action():
        done_count = failed = 0
        async for member in interaction.guild.fetch_members(limit=None):
            if member.nick:
                try:
                    check_member(interaction, member)
                    await member.edit(nick=None)
                    done_count += 1
                except (ValueError, discord.HTTPException):
                    failed += 1
        return f"Reset {done_count} nicknames. Skipped {failed}."

    await confirm(interaction, "Reset EVERY nickname?", action)


# ----- purge -----
purge_group = mod_root("purge", "Delete messages")


@purge_group.command(name="amount", description="Delete a number of messages")
async def purge_amount(interaction: discord.Interaction,
                       amount: app_commands.Range[int, 1, 500]):
    await interaction.response.defer(ephemeral=True)
    gone = await interaction.channel.purge(limit=amount)
    await interaction.followup.send(f"Deleted {len(gone)} messages.", ephemeral=True)


@purge_group.command(name="all", description="Delete all messages in this channel")
async def purge_all(interaction: discord.Interaction):
    async def action():
        gone = await interaction.channel.purge(limit=None)
        return f"Deleted {len(gone)} messages."

    await confirm(interaction, "Delete ALL messages in this channel?", action)


@purge_group.command(name="word", description="Delete recent messages containing a word")
async def purge_word(interaction: discord.Interaction, word: str):
    await interaction.response.defer(ephemeral=True)
    gone = await interaction.channel.purge(
        limit=500, check=lambda m: word.lower() in m.content.lower())
    await interaction.followup.send(
        f"Deleted {len(gone)} messages (checked the last 500).", ephemeral=True)


@purge_group.command(name="user", description="Delete a user's newest 100 messages")
async def purge_user(interaction: discord.Interaction, user: discord.User):
    async def action():
        found = []
        for ch in interaction.guild.text_channels:
            try:
                async for m in ch.history(limit=200):
                    if m.author.id == user.id:
                        found.append(m)
            except discord.HTTPException:
                pass
        found.sort(key=lambda m: m.created_at, reverse=True)
        count = 0
        for m in found[:100]:
            try:
                await m.delete()
                count += 1
            except discord.HTTPException:
                pass
        return f"Deleted {count} messages from {user.display_name}."

    await confirm(interaction, f"Delete {user.display_name}'s newest messages?", action)


# ----- recurring messages and embeds -----
RECFILE = "recurring.json"
rec_group = mod_root("recurring", "Recurring posts")
rec_msg = mod_sub("message", rec_group)
rec_emb = mod_sub("embed", rec_group)
Minutes = app_commands.Range[int, 5, 10080]


def rec_choices(kind, current):
    return [app_commands.Choice(name=f"{k}: {v.get('title') or v.get('content')}"[:100],
                                value=k)
            for k, v in read_json(RECFILE).items()
            if v["kind"] == kind
            and current.lower() in str(v.get("title") or v.get("content")).lower()][:25]


async def pick_rec_msg(interaction: discord.Interaction, current: str):
    return rec_choices("message", current)


async def pick_rec_emb(interaction: discord.Interaction, current: str):
    return rec_choices("embed", current)


def rec_add(item):
    data = read_json(RECFILE)
    key = str(max(map(int, data), default=0) + 1)
    item["next"] = discord.utils.utcnow().timestamp() + item["minutes"] * 60
    data[key] = item
    write_json(RECFILE, data)
    return key


def rec_change(key, kind, **changes):
    data = read_json(RECFILE)
    if key not in data or data[key]["kind"] != kind:
        raise ValueError("Not found. Pick it from the list.")
    data[key].update({k: v for k, v in changes.items() if v is not None})
    if changes.get("minutes"):
        data[key]["next"] = discord.utils.utcnow().timestamp() + changes["minutes"] * 60
    write_json(RECFILE, data)


def rec_remove(key, kind):
    data = read_json(RECFILE)
    if key not in data or data[key]["kind"] != kind:
        raise ValueError("Not found. Pick it from the list.")
    del data[key]
    write_json(RECFILE, data)


@rec_msg.command(name="set", description="Create a recurring message")
async def rec_msg_set(interaction: discord.Interaction, channel: discord.TextChannel,
                      minutes: Minutes, message: app_commands.Range[str, 1, 2000]):
    key = rec_add({"kind": "message", "channel": channel.id, "minutes": minutes,
                   "content": message})
    await private(interaction, f"Recurring message #{key} created.")


@rec_msg.command(name="edit", description="Edit a recurring message")
@app_commands.autocomplete(item=pick_rec_msg)
async def rec_msg_edit(interaction: discord.Interaction, item: str,
                       message: app_commands.Range[str, 1, 2000] = None,
                       minutes: Minutes = None, channel: discord.TextChannel = None):
    rec_change(item, "message", content=message, minutes=minutes,
               channel=channel.id if channel else None)
    await private(interaction, "Updated.")


@rec_msg.command(name="delete", description="Delete a recurring message")
@app_commands.autocomplete(item=pick_rec_msg)
async def rec_msg_delete(interaction: discord.Interaction, item: str):
    rec_remove(item, "message")
    await private(interaction, "Deleted.")


@rec_emb.command(name="set", description="Create a recurring embed")
async def rec_emb_set(interaction: discord.Interaction, channel: discord.TextChannel,
                      minutes: Minutes, title: app_commands.Range[str, 1, 256],
                      description: app_commands.Range[str, 1, 4000]):
    key = rec_add({"kind": "embed", "channel": channel.id, "minutes": minutes,
                   "title": title, "content": description})
    await private(interaction, f"Recurring embed #{key} created.")


@rec_emb.command(name="edit", description="Edit a recurring embed")
@app_commands.autocomplete(item=pick_rec_emb)
async def rec_emb_edit(interaction: discord.Interaction, item: str,
                       title: app_commands.Range[str, 1, 256] = None,
                       description: app_commands.Range[str, 1, 4000] = None,
                       minutes: Minutes = None, channel: discord.TextChannel = None):
    rec_change(item, "embed", title=title, content=description, minutes=minutes,
               channel=channel.id if channel else None)
    await private(interaction, "Updated.")


@rec_emb.command(name="delete", description="Delete a recurring embed")
@app_commands.autocomplete(item=pick_rec_emb)
async def rec_emb_delete(interaction: discord.Interaction, item: str):
    rec_remove(item, "embed")
    await private(interaction, "Deleted.")


@rec_group.command(name="list", description="List recurring messages and embeds")
async def rec_list(interaction: discord.Interaction):
    lines = [f"#{k} {v['kind']} • <#{v['channel']}> • every {v['minutes']} min • "
             f"{(v.get('title') or v['content'])[:50]}"
             for k, v in read_json(RECFILE).items()]
    await private(interaction, "\n".join(lines)[:2000] or "Nothing recurring.")


@tasks.loop(minutes=1)
async def mod_loop():
    guild = bot.get_guild(SERVER_ID)
    if not guild:
        return
    now = discord.utils.utcnow().timestamp()
    data = read_json(RECFILE)
    due = [k for k, v in data.items() if v["next"] <= now]
    for key in due:
        data[key]["next"] = now + data[key]["minutes"] * 60
    if due:
        write_json(RECFILE, data)
    for key in due:
        v = data[key]
        channel = guild.get_channel(v["channel"])
        try:
            if channel and v["kind"] == "message":
                await channel.send(v["content"])
            elif channel:
                await channel.send(embed=discord.Embed(
                    title=v["title"], description=v["content"], color=0x3498DB))
        except discord.HTTPException as e:
            print(f"Recurring post #{key} failed: {e}")
    watched = read_json(MFILE)
    for key, m in watched.items():
        category, channel = guild.get_channel(int(key)), guild.get_channel(m["channel"])
        if not category or not channel:
            continue
        full = len(category.channels) >= m["limit"]
        if full and not m["alerted"]:
            try:
                await channel.send(f"⚠️ Category **{category.name}** has "
                                   f"{len(category.channels)} channels (max 50).")
            except discord.HTTPException:
                continue
        m["alerted"] = full
    if watched:
        write_json(MFILE, watched)


@mod_loop.before_loop
async def before_mod_loop():
    await bot.wait_until_ready()


# ----- role -----
role_group = mod_root("role", "Role tools")
role_add = mod_sub("add", role_group)
role_remove = mod_sub("remove", role_group)


@role_group.command(name="user", description="Toggle a role for one user")
async def role_user(interaction: discord.Interaction, user: discord.Member,
                    role: discord.Role):
    check_role(interaction, role)
    if role in user.roles:
        await user.remove_roles(role)
        await private(interaction, f"Removed {role.mention} from {user.mention}.")
    else:
        await user.add_roles(role)
        await private(interaction, f"Added {role.mention} to {user.mention}.")


async def bulk_role(interaction, role, adding):
    check_role(interaction, role)
    if adding and role.permissions.administrator:
        raise ValueError("I won't give an administrator role to everyone.")

    async def action():
        count = failed = 0
        async for member in interaction.guild.fetch_members(limit=None):
            if (role in member.roles) != adding:
                try:
                    if adding:
                        await member.add_roles(role)
                    else:
                        await member.remove_roles(role)
                    count += 1
                except discord.HTTPException:
                    failed += 1
        return f"{'Added' if adding else 'Removed'} {role.name}: {count} members, {failed} failed."

    verb = "Add this role to EVERY member:" if adding else "Remove this role from everyone:"
    await confirm(interaction, f"{verb} **{role.name}**?", action)


@role_add.command(name="all", description="Add a role to every member")
async def role_add_all(interaction: discord.Interaction, role: discord.Role):
    await bulk_role(interaction, role, True)


@role_remove.command(name="all", description="Remove a role from every member")
async def role_remove_all(interaction: discord.Interaction, role: discord.Role):
    await bulk_role(interaction, role, False)


@role_group.command(name="list", description="View members who have a role")
async def role_list(interaction: discord.Interaction, role: discord.Role):
    await interaction.response.defer(ephemeral=True)
    found = [m.mention async for m in interaction.guild.fetch_members(limit=None)
             if role in m.roles]
    card = discord.Embed(title=f"{role.name}: {len(found)} members", color=role.colour,
                         description="\n".join(found[:100]) or "Nobody has this role.")
    await interaction.followup.send(embed=card, ephemeral=True)


# ----- server -----
srv_group = mod_root("server", "Server information")


@srv_group.command(name="info", description="View detailed server information")
async def server_info(interaction: discord.Interaction):
    g = interaction.guild
    card = discord.Embed(title=g.name, color=0x3498DB)
    for label, value in (
            ("Owner", f"<@{g.owner_id}>"), ("Members", g.member_count),
            ("Created", discord.utils.format_dt(g.created_at, "D")),
            ("Roles", len(g.roles)), ("Text channels", len(g.text_channels)),
            ("Voice channels", len(g.voice_channels)),
            ("Categories", len(g.categories)), ("Boosts", g.premium_subscription_count),
            ("Emojis", len(g.emojis))):
        card.add_field(name=label, value=str(value))
    if g.icon:
        card.set_thumbnail(url=g.icon.url)
    await interaction.response.send_message(embed=card)


@srv_group.command(name="banlist", description="View the server ban list")
async def server_banlist(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    lines = [f"• {b.user} ({b.user.id}): {b.reason or 'no reason'}"[:150]
             async for b in interaction.guild.bans(limit=50)]
    await interaction.followup.send(
        ("\n".join(lines) or "Nobody is banned.")[:2000], ephemeral=True)


# ----- tickets (match rooms) -----
ticket_group = mod_root("ticket", "Match tickets")


def ticket_tournament(channel_id):
    for t in tload().values():
        if channel_id in t["rooms"].values() or channel_id in t.get("closed", []):
            return t
    raise ValueError("Use this inside a match room created by the bot.")


def mark_done(channel_id, value):
    data = load()
    for d in data.values():
        if d["channel"] == channel_id:
            d["done"] = value
    save(data)


@ticket_group.command(name="close", description="Close this ticket")
async def ticket_close(interaction: discord.Interaction):
    t = ticket_tournament(interaction.channel_id)
    await interaction.response.defer(ephemeral=True)
    await close_room(interaction, interaction.channel, t)
    await interaction.followup.send("Ticket closed.", ephemeral=True)


@ticket_group.command(name="reopen", description="Reopen a closed ticket")
async def ticket_reopen(interaction: discord.Interaction):
    t = ticket_tournament(interaction.channel_id)
    await interaction.response.defer(ephemeral=True)
    channel = interaction.channel
    overwrites = channel.overwrites
    cfg = t.get("settings", {})
    for role_key in ("admin_role", "helper_role"):
        role = channel.guild.get_role(cfg.get(role_key, 0))
        if role:
            overwrites[role] = discord.PermissionOverwrite(view_channel=True,
                                                           send_messages=True)
    for user_id in read_json("closed.json").get(str(channel.id), []):
        try:
            member = await channel.guild.fetch_member(user_id)
            overwrites[member] = discord.PermissionOverwrite(view_channel=True,
                                                             send_messages=True)
        except discord.HTTPException:
            pass
    options = [channel.guild.get_channel(cfg.get(f"ticket_open_category_{i}", 0))
               for i in range(1, 5)]
    category = next((c for c in options if c and len(c.channels) < 50), channel.category)
    mark_done(channel.id, False)
    set_closed(channel.id, False)
    await channel.edit(overwrites=overwrites, category=category)
    await channel.send(f"🔓 Ticket reopened by {interaction.user.mention}.")
    await interaction.followup.send("Ticket reopened.", ephemeral=True)
    dot = "🟢" if any(d["channel"] == channel.id for d in load().values()) else "🟠"
    task = asyncio.create_task(channel.edit(name=f"{dot}{channel.name.lstrip('🟠🟢🔴✅')}"))
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


@ticket_group.command(name="delete", description="Delete this ticket channel")
async def ticket_delete(interaction: discord.Interaction):
    t = ticket_tournament(interaction.channel_id)
    channel = interaction.channel

    async def action():
        await save_transcript(channel, t)
        mark_done(channel.id, True)
        await channel.delete(reason=f"Deleted by {interaction.user}")
        return "Ticket deleted."

    await confirm(interaction, "Delete this ticket channel?", action)


# ----- timeout -----
timeout_group = mod_root("timeout", "Timeouts")


@timeout_group.command(name="add", description="Timeout a user")
async def timeout_add(interaction: discord.Interaction, user: discord.Member,
                      minutes: app_commands.Range[int, 1, 40320], reason: str = None):
    if user.id == interaction.user.id:
        return await private(interaction, "You can't timeout yourself.")
    check_member(interaction, user)
    await user.timeout(timedelta(minutes=minutes), reason=reason)
    await interaction.response.send_message(
        f"🔇 {user.mention} timed out for {minutes} minutes."
        + (f" Reason: {reason[:500]}" if reason else ""))


@timeout_group.command(name="remove", description="Remove a timeout")
async def timeout_remove(interaction: discord.Interaction, user: discord.Member):
    check_member(interaction, user)
    await user.timeout(None)
    await interaction.response.send_message(f"🔊 Timeout removed for {user.mention}.")


# ----- user info panel -----
UFILE = "panels.json"
uinfo_group = mod_root("userinfo", "User info panels")
uinfo_panel = mod_sub("panel", uinfo_group)


class UserInfoPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="View my info", emoji="👤", custom_id="userinfo:me",
                       style=discord.ButtonStyle.primary)
    async def me(self, interaction: discord.Interaction, button: discord.ui.Button):
        m = interaction.user
        card = discord.Embed(title=str(m), color=m.colour)
        card.set_thumbnail(url=m.display_avatar.url)
        card.add_field(name="User ID", value=str(m.id), inline=False)
        card.add_field(name="Account created",
                       value=discord.utils.format_dt(m.created_at, "D"))
        card.add_field(name="Joined", value=discord.utils.format_dt(m.joined_at, "D")
                       if m.joined_at else "Unknown")
        roles = " ".join(r.mention for r in reversed(m.roles[1:]))
        card.add_field(name="Roles", value=roles[:1024] or "None", inline=False)
        await interaction.response.send_message(embed=card, ephemeral=True)


def panel_card(title, description):
    return discord.Embed(title=title, description=description, color=0x9B59B6)


@uinfo_panel.command(name="set", description="Create a user info panel")
async def panel_set(interaction: discord.Interaction, channel: discord.TextChannel,
                    title: app_commands.Range[str, 1, 256] = "👤 User Info",
                    description: str = "Tap the button to see your details."):
    message = await channel.send(embed=panel_card(title, description[:4000]),
                                 view=UserInfoPanel())
    data = read_json(UFILE)
    data[str(channel.id)] = message.id
    write_json(UFILE, data)
    await private(interaction, f"Panel created in {channel.mention}.")


async def get_panel(channel):
    message_id = read_json(UFILE).get(str(channel.id))
    if not message_id:
        raise ValueError("There is no panel in that channel.")
    return await channel.fetch_message(message_id)


@uinfo_panel.command(name="edit", description="Edit a user info panel")
async def panel_edit(interaction: discord.Interaction, channel: discord.TextChannel,
                     title: app_commands.Range[str, 1, 256] = None,
                     description: str = None):
    message = await get_panel(channel)
    old = message.embeds[0]
    await message.edit(embed=panel_card(title or old.title,
                                        (description or old.description)[:4000]))
    await private(interaction, "Panel updated.")


@uinfo_panel.command(name="delete", description="Delete a user info panel")
async def panel_delete(interaction: discord.Interaction, channel: discord.TextChannel):
    try:
        await (await get_panel(channel)).delete()
    except discord.NotFound:
        pass
    data = read_json(UFILE)
    data.pop(str(channel.id), None)
    write_json(UFILE, data)
    await private(interaction, "Panel deleted.")


for group in (cm_group, channel_group, clear_group, nick_group, purge_group, rec_group,
              role_group, srv_group, ticket_group, timeout_group, uinfo_group):
    bot.tree.add_command(group)


setup_before_mod = bot.setup_hook


async def setup_with_mod():
    await setup_before_mod()
    bot.add_view(UserInfoPanel())
    mod_loop.start()


bot.setup_hook = setup_with_mod


# ===================== USER, SERVER PROFILE, STAFF WORK =====================
PROFILES = "profiles.json"
profile_group = app_commands.Group(name="profile", description="Game profiles")
Short = app_commands.Range[str, 1, 60]


def profile_save(user_id, **fields):
    data = read_json(PROFILES)
    item = data.setdefault(str(user_id), {})
    item.update({k: v for k, v in fields.items() if v})
    write_json(PROFILES, data)


@profile_group.command(name="create", description="Create your game profile")
async def profile_create(interaction: discord.Interaction, game_name: Short,
                         game_id: Short, region: Short = None,
                         about: app_commands.Range[str, 1, 300] = None):
    if str(interaction.user.id) in read_json(PROFILES):
        return await private(interaction, "You have a profile. Use /profile edit.")
    profile_save(interaction.user.id, game_name=game_name, game_id=game_id,
                 region=region, about=about)
    await private(interaction, "✅ Profile created.")


@profile_group.command(name="edit", description="Edit your game profile")
async def profile_edit(interaction: discord.Interaction, game_name: Short = None,
                       game_id: Short = None, region: Short = None,
                       about: app_commands.Range[str, 1, 300] = None):
    if str(interaction.user.id) not in read_json(PROFILES):
        return await private(interaction, "Create one first with /profile create.")
    profile_save(interaction.user.id, game_name=game_name, game_id=game_id,
                 region=region, about=about)
    await private(interaction, "✅ Profile updated.")


@profile_group.command(name="delete", description="Delete your game profile")
async def profile_delete(interaction: discord.Interaction):
    data = read_json(PROFILES)
    found = data.pop(str(interaction.user.id), None)
    write_json(PROFILES, data)
    await private(interaction, "Profile deleted." if found else "You have no profile.")


@profile_group.command(name="view", description="View a user's game profile")
async def profile_view(interaction: discord.Interaction, user: discord.Member = None):
    user = user or interaction.user
    item = read_json(PROFILES).get(str(user.id))
    if not item:
        return await private(interaction, f"{user.display_name} has no profile yet.")
    card = discord.Embed(title=f"🎮 {user.display_name}", color=0x9B59B6)
    card.set_thumbnail(url=user.display_avatar.url)
    for label, key in (("Game name", "game_name"), ("Game ID", "game_id"),
                       ("Region", "region"), ("About", "about")):
        if item.get(key):
            card.add_field(name=label, value=item[key], inline=key != "about")
    await interaction.response.send_message(embed=card)


bot.tree.add_command(profile_group)


@bot.tree.command(description="Show a user's avatar")
async def avatar(interaction: discord.Interaction, user: discord.Member = None):
    user = user or interaction.user
    card = discord.Embed(title=f"{user.display_name}'s avatar", color=0x3498DB)
    card.set_image(url=user.display_avatar.url)
    await interaction.response.send_message(embed=card)


@bot.tree.command(name="time", description="Show the current UTC time")
async def time_command(interaction: discord.Interaction):
    now = discord.utils.utcnow()
    await interaction.response.send_message(
        f"🕒 **{now:%H:%M} UTC**, {now:%A %d %B %Y}\n"
        f"🌍 Your time: {discord.utils.format_dt(now, 'F')}")


@bot.tree.command(description="Convert UTC time to your local time")
async def localtime(interaction: discord.Interaction,
                    hour: app_commands.Range[int, 0, 23],
                    minute: app_commands.Range[int, 0, 59] = 0,
                    day: app_commands.Range[int, 1, 31] = None,
                    month: app_commands.Range[int, 1, 12] = None,
                    year: app_commands.Range[int, 2026, 2100] = None):
    now = discord.utils.utcnow()
    try:
        when = datetime(year or now.year, month or now.month, day or now.day,
                        hour, minute, tzinfo=timezone.utc)
    except ValueError:
        return await private(interaction, "That date does not exist.")
    await interaction.response.send_message(
        f"**{when:%d %B %Y, %H:%M} UTC** is {discord.utils.format_dt(when, 'F')} "
        f"for you ({discord.utils.format_dt(when, 'R')}).")


LANGUAGES = {"English": "en", "Hindi": "hi", "Malayalam": "ml", "Tamil": "ta",
             "Urdu": "ur", "Arabic": "ar", "Indonesian": "id", "Spanish": "es",
             "French": "fr", "German": "de", "Portuguese": "pt", "Russian": "ru",
             "Turkish": "tr", "Chinese": "zh-CN", "Japanese": "ja", "Korean": "ko",
             "Vietnamese": "vi", "Thai": "th", "Bengali": "bn", "Persian": "fa"}


@bot.tree.command(description="Translate text to another language")
@app_commands.choices(language=[app_commands.Choice(name=n, value=v)
                                for n, v in LANGUAGES.items()])
async def translate(interaction: discord.Interaction,
                    text: app_commands.Range[str, 1, 450],
                    language: app_commands.Choice[str]):
    await interaction.response.defer()
    if len(text.encode("utf-8")) > 500:
        return await interaction.followup.send("That text is too long. Send less.")
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            async with session.get("https://api.mymemory.translated.net/get",
                                   params={"q": text,
                                           "langpair": f"autodetect|{language.value}"}) as r:
                data = await r.json(content_type=None)
        if str(data.get("responseStatus")) != "200":
            raise ValueError("The translator refused that text.")
        result_text = data["responseData"]["translatedText"]
    except (aiohttp.ClientError, asyncio.TimeoutError, KeyError):
        raise ValueError("The translation service is not reachable.") from None
    await interaction.followup.send(f"🌐 **{language.name}:** {result_text}"[:2000])


@bot.tree.command(name="user", description="Get information about a user")
async def user_command(interaction: discord.Interaction, member: discord.Member = None):
    m = member or interaction.user
    card = discord.Embed(title=str(m), color=m.colour)
    card.set_thumbnail(url=m.display_avatar.url)
    card.add_field(name="ID", value=str(m.id), inline=False)
    card.add_field(name="Account created", value=discord.utils.format_dt(m.created_at, "D"))
    card.add_field(name="Joined", value=discord.utils.format_dt(m.joined_at, "D")
                   if m.joined_at else "Unknown")
    roles = " ".join(r.mention for r in reversed(m.roles[1:]))
    card.add_field(name="Roles", value=roles[:1024] or "None", inline=False)
    await interaction.response.send_message(embed=card)


# ----- the bot's profile in this server -----
SPFILE = "serverprofile.json"
serverprofile = AdminGroup(name="serverprofile", description="Bot profile in this server",
                           default_permissions=admins)


async def patch_me(guild_id, payload):
    route = discord.http.Route("PATCH", "/guilds/{guild_id}/members/@me",
                               guild_id=guild_id)
    await bot.http.request(route, json=payload)


async def data_uri(file):
    if file.content_type not in ("image/png", "image/jpeg", "image/gif") \
            or file.size > 8_000_000:
        raise ValueError("Use a PNG, JPG or GIF under 8 MB.")
    encoded = base64.b64encode(await file.read()).decode()
    return f"data:{file.content_type};base64,{encoded}"


@serverprofile.command(name="set", description="Set the bot's avatar, banner, nickname or bio")
async def sp_set(interaction: discord.Interaction, nickname: app_commands.Range[str, 1, 32] = None,
                 bio: app_commands.Range[str, 1, 190] = None,
                 avatar_image: discord.Attachment = None,
                 banner_image: discord.Attachment = None):
    await interaction.response.defer(ephemeral=True)
    payload = {}
    if nickname:
        payload["nick"] = nickname
    if bio:
        payload["bio"] = bio
    if avatar_image:
        payload["avatar"] = await data_uri(avatar_image)
    if banner_image:
        payload["banner"] = await data_uri(banner_image)
    if not payload:
        return await interaction.followup.send("Choose something to change.", ephemeral=True)
    await patch_me(interaction.guild_id, payload)
    if bio:
        write_json(SPFILE, {"bio": bio})
    await interaction.followup.send("✅ Server profile updated.", ephemeral=True)


@serverprofile.command(name="reset", description="Clear the bot's server profile")
async def sp_reset(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    await patch_me(interaction.guild_id,
                   {"nick": None, "bio": None, "avatar": None, "banner": None})
    write_json(SPFILE, {})
    await interaction.followup.send("Server profile cleared.", ephemeral=True)


@serverprofile.command(name="show", description="View the bot's server profile")
async def sp_show(interaction: discord.Interaction):
    me = await interaction.guild.fetch_member(bot.user.id)
    card = discord.Embed(title=me.display_name, color=0x3498DB)
    card.set_thumbnail(url=me.display_avatar.url)
    card.add_field(name="Nickname", value=me.nick or "None")
    card.add_field(name="Bio", value=read_json(SPFILE).get("bio") or "None set here")
    if me.guild_banner:
        card.set_image(url=me.guild_banner.url)
    await private_card(interaction, card)


async def private_card(interaction, card):
    await interaction.response.send_message(embed=card, ephemeral=True)


bot.tree.add_command(serverprofile)


class PlainEmbed(discord.Embed):
    plain = True


def work_list(records, role):
    """[(user_id, matches, rounds)] for judge, recorder or both."""
    found = {}
    for r in records:
        judge, recorder = r["judge"], r["recorder"]
        if role == "both":
            user_id = judge if judge == recorder else None
        else:
            user_id = r[role] if judge != recorder else None
        if not user_id:
            continue
        entry = found.setdefault(user_id, [0, set()])
        entry[0] += 1
        if r.get("stage"):
            entry[1].add((r["tour"], r["stage"]))
    return sorted(((u, n, len(rounds)) for u, (n, rounds) in found.items()),
                  key=lambda x: -x[1])


@staff_group.command(name="work", description="View staff work statistics")
@app_commands.autocomplete(tournament_name=pick_tournament)
async def staff_work(interaction: discord.Interaction, tournament_name: str = None,
                     user: discord.Member = None, include_default_wins: bool = False):
    await interaction.response.defer()
    records = [r for r in records_load().values()
               if (not tournament_name or r["tour"] == tournament_name)
               and (include_default_wins or not r["default_win"])]
    head = PlainEmbed(title="✅ Staff Work Count", color=0x9B111E, description=(
        f"🏆 **Tournament:** {tournament_name or 'All tournaments'}\n"
        f"🥀 **Default Wins:** {'Including' if include_default_wins else 'Excluding'}\n"
        f"👑 **Requested By:** {interaction.user.mention}"))
    head.set_footer(text=f"{interaction.guild.name} • "
                         f"{(tournament_name or 'All').replace(' ', '_')}")
    cards, names = [head], {}
    for title, role, color in (("👨‍⚖️ Judges", "judge", 0xFF4444),
                               ("🎥 Recorders", "recorder", 0x00D26A),
                               ("🎬 Judge & Recorder", "both", 0x3B82F6)):
        rows = [x for x in work_list(records, role) if not user or x[0] == user.id]
        lines = []
        for number, (user_id, matches, rounds) in enumerate(rows[:15], 1):
            if user_id not in names:
                try:
                    names[user_id] = (await interaction.guild.fetch_member(user_id)).name
                except discord.HTTPException:
                    names[user_id] = "left the server"
            line = (f"{number}. <@{user_id}> **{discord.utils.escape_markdown(names[user_id])}**"
                    f" - `{matches}` {'match' if matches == 1 else 'matches'}")
            if rounds:
                line += f" (`{rounds}` {'round' if rounds == 1 else 'rounds'})"
            lines.append(line)
        if len(rows) > 15:
            lines.append(f"…and {len(rows) - 15} more. Use /get sheet for everyone.")
        cards.append(PlainEmbed(title=title, color=color,
                                description="\n".join(lines) or "No work yet."))
    await interaction.followup.send(embeds=cards)


# ===================== BOT INFO COMMANDS =====================
STARTED = discord.utils.utcnow()
CATEGORIES = [
    ("Tournament", ("tournament", "team", "assign_role", "upload_score", "correct_bracket")),
    ("Rooms", ("room", "auto_room", "delete_rooms")),
    ("Schedule", ("schedule_create", "schedule_update", "schedule_refresh",
                  "schedule_delete", "schedule", "event",
                  "result", "result_delete")),
    ("Attendance", ("attendance", "get", "link", "work", "set_work")),
    ("Roles", ("addrole", "removerole", "createrole", "deleterole")),
    ("Messages", ("say", "announce", "mention", "reply", "react")),
    ("Settings", ("settings", "staff", "set_emoji", "serverprofile", "master", "master_access")),
    ("Fun & Tools", ("maps", "timer", "ping", "hello")),
    ("Mod", ("categorymonitor", "channel", "clear", "clone", "embed", "nickname",
             "purge", "recurring", "role", "server", "ticket", "timeout", "userinfo")),
    ("User", ("profile", "avatar", "localtime", "time", "translate", "user")),
    ("Bot", ("bot",)),
]


def command_pages(per_page=14):
    """Every command with its description, a few categories per page."""
    everything = [c for c in bot.tree.walk_commands()
                  if isinstance(c, app_commands.Command)]
    listed = {root for _, roots in CATEGORIES for root in roots}
    other = tuple({c.qualified_name.split()[0] for c in everything} - listed)
    rows = []
    for title, roots in CATEGORIES + [("Other", other)]:
        found = sorted((c for c in everything if c.qualified_name.split()[0] in roots),
                       key=lambda c: c.qualified_name)
        rows += [(title, c) for c in found]
    pages = []
    for i in range(0, len(rows), per_page):
        text, last = "", None
        for title, c in rows[i:i + per_page]:
            if title != last:
                text += f"\n## {title}\n"
                last = title
            text += f"**/{c.qualified_name}**\n{c.description}\n"
        pages.append(text.strip())
    return pages


VERSION = "3.0.0"
ABOUT = {
    "Tournament": "Tournament setup and bracket tools.",
    "Rooms": "Match rooms.",
    "Schedule": "Match scheduling, updates and results.",
    "Attendance": "Attendance, links and work tracking.",
    "Roles": "Role tools.", "Messages": "Send and manage messages.",
    "Settings": "Bot configuration and staff settings.",
    "User": "Profiles and user information.",
    "Mod": "Moderation, channels, roles and utility tools.",
    "Fun & Tools": "Small extras.", "Bot": "Bot information and utility pages.",
}


def system_info():
    """RAM used, total RAM and CPU name (Linux)."""
    used = total = cpu = "unknown"
    try:
        with open("/proc/self/status") as f:
            kb = next(int(x.split()[1]) for x in f if x.startswith("VmRSS"))
            used = f"{kb / 1024:.2f} MB"
        with open("/proc/meminfo") as f:
            total = f"{int(f.readline().split()[1]) / 1048576:.2f} GB"
        with open("/proc/cpuinfo") as f:
            cpu = next(x.split(":", 1)[1].strip() for x in f if x.startswith("model name"))
    except (OSError, StopIteration, ValueError):
        pass
    return used, total, cpu


def uptime():
    seconds = int((discord.utils.utcnow() - STARTED).total_seconds())
    d, rest = divmod(seconds, 86400)
    h, rest = divmod(rest, 3600)
    m, s = divmod(rest, 60)
    return f"{d}d {h}h {m}m {s}s"


async def challonge_ping():
    start = time.perf_counter()
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
            async with session.get("https://api.challonge.com/v1/tournaments.json"):
                return f"{(time.perf_counter() - start) * 1000:.0f}ms"
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return "Unreachable"


class BotMenu(discord.ui.LayoutView):
    def __init__(self, user_id, tab, page=0):
        super().__init__(timeout=300)
        self.user_id, self.tab, self.page = user_id, tab, page

    def button(self, label, emoji_icon, tab, page=0, active=False, off=False):
        b = discord.ui.Button(
            label=label, emoji=emoji_icon, disabled=active or off,
            style=discord.ButtonStyle.primary if active else discord.ButtonStyle.secondary)

        async def click(interaction: discord.Interaction):
            if interaction.user.id != self.user_id:
                return await private(interaction, "Run /bot help to get your own menu.")
            await interaction.response.defer()
            self.tab, self.page = tab, page
            await self.draw()
            await interaction.edit_original_response(view=self)

        b.callback = click
        return b

    async def draw(self):
        ui = discord.ui
        challonge_ms = await challonge_ping() if self.tab == "Ping" else None
        owner = None
        if self.tab == "About":
            owner = (await bot.application_info()).owner
        self.clear_items()
        box = ui.Container(accent_colour=discord.Colour(
            0x2AFF00 if self.tab == "Ping" else 0xC0181F))
        box.add_item(ui.ActionRow(*[
            self.button(label, icon, label, active=self.tab == label)
            for label, icon in (("About", "🏷️"), ("Help", "📖"), ("Ping", "🏓"))]))
        box.add_item(ui.Separator())
        used, total, cpu = system_info()
        members = sum(g.member_count or 0 for g in bot.guilds)
        reach = f"📋 **Servers:** `{len(bot.guilds)}`\n👥 **Members:** `{members}`"
        picture = ui.Thumbnail(bot.user.display_avatar.url)
        if self.tab == "About":
            guild = bot.get_guild(SERVER_ID)
            box.add_item(ui.Section(
                f"# {bot.user.name}\nCreated with care for **{guild.name if guild else 'us'}**\n"
                f"🏷️ **Name:** `{bot.user.name}`\n🪪 **ID:** `{bot.user.id}`\n"
                f"🗓️ **Created On:** `{bot.user.created_at:%a %b %d %Y}`\n"
                f"👑 **Owner:** {owner.mention}", accessory=picture))
            box.add_item(ui.Separator())
            box.add_item(ui.TextDisplay(f"## 🌐 Size\n{reach}"))
            box.add_item(ui.TextDisplay(
                f"## 🗄️ Server\n⏳ **Uptime:** `{uptime()}`\n"
                f"💾 **RAM:** `{used} / {total}`\n🧠 **CPU:** `{cpu}`"))
            box.add_item(ui.TextDisplay(
                f"## ⚙️ Runtime\n🐧 **Platform:** `{sys.platform}`\n"
                f"🐍 **Python:** `{platform.python_version()}`\n"
                f"📦 **discord.py:** `{discord.__version__}`\n"
                f"🔧 **Bot Version:** `{VERSION}`"))
        elif self.tab == "Ping":
            start = time.perf_counter()
            load()
            storage = (time.perf_counter() - start) * 1000
            box.add_item(ui.Section(
                f"# 🏓 Pong!\n📶 **Discord:** `{bot.latency * 1000:.0f}ms`\n"
                f"🍃 **Storage:** `{storage:.1f}ms`\n"
                f"⚡ **Challonge:** `{challonge_ms}`", accessory=picture))
            box.add_item(ui.Separator())
            box.add_item(ui.TextDisplay(
                f"## ⚙️ Runtime\n💾 **RAM:** `{used} / {total}`\n"
                f"⏳ **Uptime:** `{uptime()}`"))
            box.add_item(ui.Separator())
            box.add_item(ui.TextDisplay(f"## 🌐 Reach\n{reach}"))
        else:
            pages = command_pages()
            self.page %= len(pages)
            box.add_item(ui.TextDisplay(pages[self.page][:3800]))
            box.add_item(ui.Separator())
            box.add_item(ui.TextDisplay(f"-# Page {self.page + 1}/{len(pages)}"))
            box.add_item(ui.ActionRow(
                self.button("Previous", "⏪", "Help", self.page - 1, off=self.page == 0),
                self.button(f"{self.page + 1}/{len(pages)}", "📂", "Help", self.page,
                            active=True),
                self.button("Next", "⏩", "Help", self.page + 1,
                            off=self.page == len(pages) - 1)))
        self.add_item(box)


async def open_menu(interaction, tab):
    await interaction.response.defer()
    menu = BotMenu(interaction.user.id, tab)
    await menu.draw()
    await interaction.followup.send(view=menu)


bot_group = app_commands.Group(name="bot", description="Bot information")


@bot_group.command(name="about", description="View bot information and statistics")
async def bot_about(interaction: discord.Interaction):
    await open_menu(interaction, "About")


@bot_group.command(name="help", description="Browse the command list")
async def bot_help(interaction: discord.Interaction):
    await open_menu(interaction, "Help")


@bot_group.command(name="ping", description="Check latency and uptime")
async def bot_ping(interaction: discord.Interaction):
    await open_menu(interaction, "Ping")


bot.tree.add_command(bot_group)


# ===================== MASTER EDIT =====================
THEMEFILE = "theme.json"
EMOJI_RE = re.compile("(?:[\U0001F000-\U0001FAFF\u2300-\u23FF\u2600-\u27BF\u2B00-\u2BFF]"
                      "\uFE0F?(?:\u200D[\u2600-\u27BF\U0001F000-\U0001FAFF]\uFE0F?)*)")
try:
    with open(__file__, encoding="utf-8") as source:
        ALL_EMOJIS = list(dict.fromkeys(EMOJI_RE.findall(source.read())))
except (OSError, NameError):
    ALL_EMOJIS = []

# name: how to recognise the card
CARDS = {
    "Schedule": lambda e: e.get("color") == 0xF5B700 and "image" in e,
    "Result": lambda e: ("Result UTC Time" in e.get("description", "")
                         and "Staff Attendance" not in e.get("title", "")),
}
for phrase in ("Staff Assigned", "Match Updated", "Channel Closed", "Staff Attendance",
               "Staff Recruitment", "Staff Removal", "Recording Link Added",
               "Missing Links", "Scheduled Matches", "Matches Needing Staff",
               "Staff Work", "Current Bot Settings", "Staff Configuration"):
    CARDS[phrase] = lambda e, p=phrase: p in e.get("title", "")

theme_cache = read_json(THEMEFILE)


def theme_save():
    write_json(THEMEFILE, theme_cache)


def themed(text):
    """Swap in the chosen emojis and words, in one pass."""
    if not isinstance(text, str):
        return text
    swaps = {**theme_cache.get("words", {}), **theme_cache.get("emojis", {})}
    if not swaps:
        return text
    pattern = "|".join(map(re.escape, sorted(swaps, key=len, reverse=True)))
    return re.sub(pattern, lambda m: swaps[m.group(0)], text)


def bigger(text):
    """Make lines with an animated emoji a bit larger."""
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if "<a:" in line and not line.startswith(("#", "-#", "> #")):
            lines[i] = ("> ### " + line[2:]) if line.startswith("> ") else "### " + line
    result = "\n".join(lines)
    return result if len(result) <= 2000 else text


def theme_embed(data):
    for name, matches in CARDS.items():
        style = theme_cache.get("cards", {}).get(name)
        if not style or not matches(data):
            continue
        if style.get("title"):
            before, mark, after = style["title"].partition("{title}")
            title = data.get("title", "")
            if not (mark and title.startswith(before) and title.endswith(after)):
                data["title"] = style["title"].replace("{title}", title)[:256]
        if style.get("color") is not None:
            data["color"] = style["color"]
        if style.get("picture"):
            data["thumbnail"] = {"url": style["picture"]}
        break
    for key in ("title", "description"):
        if key in data:
            data[key] = themed(data[key])
    if "description" in data:
        data["description"] = bigger(data["description"])
    for field in data.get("fields", []):
        field["name"], field["value"] = themed(field["name"]), themed(field["value"])
    if "footer" in data and "text" in data["footer"]:
        data["footer"]["text"] = themed(data["footer"]["text"])
    return data


DIVIDER = "▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬"


def polish(data):
    """Server header, divider, footer and time on every embed. Safe to repeat."""
    guild = bot.get_guild(SERVER_ID)
    data.setdefault("color", 0x5865F2)
    text = data.get("description")
    if text and not text.startswith(DIVIDER):
        data["description"] = f"{DIVIDER}\n{text}"[:4096]
    data.setdefault("timestamp", discord.utils.utcnow().isoformat())
    if not guild:
        return data
    icon = guild.icon.url if guild.icon else None
    if "author" not in data:
        data["author"] = {"name": guild.name, **({"icon_url": icon} if icon else {})}
    footer = data.setdefault("footer", {})
    note = footer.get("text", "")
    if bot.user and bot.user.name not in note:
        footer["text"] = f"{note} • {bot.user.name}".strip(" •")[:2048]
        footer.setdefault("icon_url", bot.user.display_avatar.url)
    if icon and "thumbnail" not in data and "image" not in data:
        data["thumbnail"] = {"url": icon}
    return data


def install_theme():
    """Apply the theme to everything the bot sends."""
    embed_dict = discord.Embed.to_dict
    def styled(self):
        data = theme_embed(copy.deepcopy(dict(embed_dict(self))))
        return data if getattr(self, "plain", False) else polish(data)

    discord.Embed.to_dict = styled

    text_dict = discord.ui.TextDisplay.to_component_dict

    def text_component(self):
        data = text_dict(self)
        data["content"] = bigger(themed(data["content"]))
        return data

    discord.ui.TextDisplay.to_component_dict = text_component
    button_dict = discord.ui.Button.to_component_dict

    def button_component(self):
        data = button_dict(self)
        if "label" in data:
            data["label"] = themed(data["label"])
        old = (data.get("emoji") or {}).get("name")
        new = theme_cache.get("emojis", {}).get(old)
        if new:
            data["emoji"] = discord.PartialEmoji.from_str(new).to_dict()
        return data

    discord.ui.Button.to_component_dict = button_component

    def wrap(owner, name):
        original = getattr(owner, name)

        async def method(self, *args, **kwargs):
            if args and isinstance(args[0], str):
                args = (bigger(themed(args[0])), *args[1:])
            if isinstance(kwargs.get("content"), str):
                kwargs["content"] = bigger(themed(kwargs["content"]))
            return await original(self, *args, **kwargs)

        setattr(owner, name, method)

    for owner, name in ((discord.abc.Messageable, "send"), (discord.Message, "edit"),
                        (discord.PartialMessage, "edit"), (discord.Webhook, "send"),
                        (discord.InteractionResponse, "send_message"),
                        (discord.InteractionResponse, "edit_message"),
                        (discord.Interaction, "edit_original_response")):
        wrap(owner, name)


install_theme()


def valid_emoji(value):
    if re.fullmatch(r"<a?:\w{2,32}:\d{15,21}>", value):
        return True
    return bool(EMOJI_RE.fullmatch(value))


class EmojiForm(discord.ui.Modal, title="Change emoji"):
    new = discord.ui.TextInput(label="New emoji (empty = default)", required=False,
                               placeholder="🔥 or <a:name:id>", max_length=80)

    def __init__(self, old):
        super().__init__()
        self.old = old

    async def on_submit(self, interaction: discord.Interaction):
        value = self.new.value.strip()
        chosen = theme_cache.setdefault("emojis", {})
        if not value:
            chosen.pop(self.old, None)
        elif valid_emoji(value):
            chosen[self.old] = value
        else:
            return await private(interaction, "That isn't an emoji. Nothing changed.")
        theme_save()
        await private(interaction, "Saved.")


class CardForm(discord.ui.Modal, title="Edit card"):
    heading = discord.ui.TextInput(label="Title ({title} keeps the old one)",
                                   required=False, max_length=200)
    color = discord.ui.TextInput(label="Color like #ff0000", required=False, max_length=7)
    picture = discord.ui.TextInput(label="Corner picture/GIF link", required=False,
                                   max_length=400)

    def __init__(self, card):
        super().__init__()
        self.card = card
        style = theme_cache.get("cards", {}).get(card, {})
        self.heading.default = style.get("title")
        self.color.default = (f"#{style['color']:06x}"
                              if style.get("color") is not None else None)
        self.picture.default = style.get("picture")

    async def on_submit(self, interaction: discord.Interaction):
        color, picture = self.color.value.strip(), self.picture.value.strip()
        if color and not re.fullmatch(r"#?[0-9a-fA-F]{6}", color):
            return await private(interaction, "Use a color like #ff0000.")
        if picture and not re.fullmatch(r"https?://\S+", picture):
            return await private(interaction, "The picture needs a full link.")
        style = {"title": self.heading.value.strip() or None,
                 "color": int(color.lstrip("#"), 16) if color else None,
                 "picture": picture or None}
        theme_cache.setdefault("cards", {})[self.card] = style
        theme_save()
        await private(interaction, "Saved. Empty boxes use the default.")


class WordForm(discord.ui.Modal, title="Change wording"):
    old = discord.ui.TextInput(label="Exact text the bot shows now", min_length=3,
                               max_length=100)
    new = discord.ui.TextInput(label="New text (empty = default)", required=False,
                               max_length=200)

    async def on_submit(self, interaction: discord.Interaction):
        words = theme_cache.setdefault("words", {})
        if self.new.value:
            words[self.old.value] = self.new.value
        else:
            words.pop(self.old.value, None)
        theme_save()
        await private(interaction, "Saved.")


class MasterPanel(discord.ui.View):
    def __init__(self, user_id):
        super().__init__(timeout=600)
        self.user_id, self.page = user_id, 0

    async def interaction_check(self, interaction: discord.Interaction):
        return interaction.user.id == self.user_id

    def picker(self, options, chosen):
        menu = discord.ui.Select(placeholder="Choose one", options=options, row=2)

        async def picked(interaction: discord.Interaction):
            await chosen(interaction, menu.values[0])

        menu.callback = picked
        for item in list(self.children):
            if isinstance(item, discord.ui.Select) or item.row == 3:
                self.remove_item(item)
        self.add_item(menu)

    def show_emojis(self):
        pages = max(1, (len(ALL_EMOJIS) + 24) // 25)
        self.page %= pages
        now = theme_cache.get("emojis", {})
        options = [discord.SelectOption(
            label=f"{e}  {'changed' if e in now else 'default'}", value=e)
            for e in ALL_EMOJIS[self.page * 25:(self.page + 1) * 25]]

        async def chosen(interaction, value):
            await interaction.response.send_modal(EmojiForm(value))

        self.picker(options, chosen)
        more = discord.ui.Button(label=f"More emojis ({self.page + 1}/{pages})", row=3)

        async def next_page(interaction: discord.Interaction):
            self.page += 1
            self.show_emojis()
            await interaction.response.edit_message(view=self)

        more.callback = next_page
        self.add_item(more)

    @discord.ui.button(label="Emojis", style=discord.ButtonStyle.primary, row=0)
    async def emojis(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.show_emojis()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Cards", style=discord.ButtonStyle.primary, row=0)
    async def cards(self, interaction: discord.Interaction, button: discord.ui.Button):
        async def chosen(inter, value):
            await inter.response.send_modal(CardForm(value))

        self.picker([discord.SelectOption(label=n) for n in CARDS], chosen)
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Words", style=discord.ButtonStyle.primary, row=0)
    async def words(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(WordForm())

    @discord.ui.button(label="Roles & channels", row=1)
    async def config(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "Change these with /settings edit and /staff setup.", ephemeral=True,
            embeds=[settings_card("⚙️ Current Bot Settings", BOT_FIELDS, 0x3498DB),
                    settings_card("✅ Staff Configuration", STAFF_FIELDS, 0x8E44AD)])

    @discord.ui.button(label="Reset look", style=discord.ButtonStyle.danger, row=1)
    async def reset(self, interaction: discord.Interaction, button: discord.ui.Button):
        theme_cache.clear()
        theme_save()
        await private(interaction, "Back to the default look.")


@bot.tree.command(description="Customize emojis, cards and wording")
@admin
@admin_only
async def master(interaction: discord.Interaction):
    await interaction.response.send_message(
        "🎛️ **Master Edit**\nPick what you want to change.",
        view=MasterPanel(interaction.user.id), ephemeral=True)


# ===================== GIFS =====================
GIF_SLOTS = ["winner", "loser", *STAFF_FIELDS]


async def pick_gif_slot(interaction: discord.Interaction, current: str):
    return [app_commands.Choice(name=s.replace("_", " ").title(), value=s)
            for s in GIF_SLOTS if current.lower() in s.replace("_", " ")][:25]


@bot.tree.command(description="Set winner, loser and staff config GIFs")
@app_commands.describe(item="Where the GIF shows",
                       gifs="Animated emoji(s), space between them. Empty removes")
@app_commands.autocomplete(item=pick_gif_slot)
@admin
@admin_only
async def set_gif(interaction: discord.Interaction, item: str, gifs: str = None):
    values = (gifs or "").split()
    if item not in GIF_SLOTS:
        return await private(interaction, "Pick the item from the list.")
    if not all(valid_emoji(v) for v in values):
        return await private(interaction, "Use emojis only, with a space between them.")
    save = settings()
    save[f"emoji_{item}"] = " ".join(values)
    with open(SFILE, "w") as f:
        json.dump(save, f)
    await private(interaction, f"Saved {item.replace('_', ' ')}: {' '.join(values) or 'default'}")


# ===================== MASTER ACCESS =====================
ACCESSFILE = "access.json"
granted = contextvars.ContextVar("granted", default=False)
# these always stay with administrators
LOCKED = {"master", "master_access", "settings edit", "staff setup", "staff recruit",
          "staff fire", "tournament add", "tournament edit"}
ADMIN_DEFAULT = set()


@bot.tree.command(description="Choose which roles can use a command")
@app_commands.choices(action=[app_commands.Choice(name=n, value=v) for n, v in
                              (("Allow role", "allow"), ("Remove role", "remove"),
                               ("Reset command to default", "reset"))])
async def master_access(interaction: discord.Interaction,
                        action: app_commands.Choice[str] = None,
                        command: str = None, role: discord.Role = None):
    rules = read_json(ACCESSFILE)
    if not action:
        lines = [f"**/{name}**: " + " ".join(f"<@&{r}>" for r in roles)
                 for name, roles in sorted(rules.items())]
        return await private(interaction, ("\n".join(lines)
                             or "No custom access yet. Everything is default.")[:2000])
    names = {c.qualified_name for c in bot.tree.walk_commands()
             if isinstance(c, app_commands.Command)}
    if command not in names:
        return await private(interaction, "Pick a command from the list.")
    if command in LOCKED:
        return await private(interaction, f"/{command} is for administrators only.")
    if action.value == "reset":
        rules.pop(command, None)
    elif not role:
        return await private(interaction, "Choose a role too.")
    elif action.value == "allow":
        if role.is_default():
            return await private(interaction, "Choose a role other than @everyone.")
        rules[command] = sorted(set(rules.get(command, [])) | {role.id})
    else:
        left = [r for r in rules.get(command, []) if r != role.id]
        if left:
            rules[command] = left
        else:
            rules.pop(command, None)
    write_json(ACCESSFILE, rules)
    who = " ".join(f"<@&{r}>" for r in rules.get(command, []))
    await private(interaction, f"/{command}: {who or 'default access'}")


@master_access.autocomplete("command")
async def pick_command(interaction: discord.Interaction, current: str):
    names = sorted(c.qualified_name for c in bot.tree.walk_commands()
                   if isinstance(c, app_commands.Command)
                   and c.qualified_name not in LOCKED)
    return [app_commands.Choice(name=f"/{n}", value=n)
            for n in names if current.lower().lstrip("/") in n][:25]


def may_use(name, user):
    """(allowed, allowed_through_a_role)"""
    if user.guild_permissions.administrator:
        return True, False
    if name in LOCKED:
        return False, False
    roles = read_json(ACCESSFILE).get(name)
    if roles:
        ok = any(user.get_role(r) for r in roles)
        return ok, ok
    return name not in ADMIN_DEFAULT, False


async def access_gate(interaction: discord.Interaction):
    command = interaction.command
    if command is None:
        return True
    ok, by_role = may_use(command.qualified_name, interaction.user)
    if ok and by_role and interaction.type is discord.InteractionType.application_command:
        # a role grant never reaches roles at or above the person's own
        for _, value in interaction.namespace:
            if isinstance(value, discord.Role) and value >= interaction.user.top_role:
                await private(interaction, "That role isn't below your highest role.")
                return False
    if not ok:
        if interaction.type is discord.InteractionType.application_command:
            await private(interaction, "Your role can't use this command.")
        return False
    granted.set(by_role)
    return True


async def allow_group(self, interaction: discord.Interaction):
    return True


def install_access():
    """Move every permission rule into access_gate so roles can be added."""
    everything = list(bot.tree.walk_commands())
    for c in everything:
        chain = [c, c.parent, c.parent.parent if c.parent else None]
        if isinstance(c, app_commands.Command) and (
                c.checks or any(x and (x.default_permissions
                                       or isinstance(x, AdminGroup)) for x in chain)):
            ADMIN_DEFAULT.add(c.qualified_name)
    for c in everything:
        c.default_permissions = None
        if isinstance(c, app_commands.Command):
            c.checks.clear()
    ADMIN_DEFAULT.add("master_access")
    AdminGroup.interaction_check = allow_group
    bot.tree.interaction_check = access_gate


install_access()


bot.run(TOKEN)
