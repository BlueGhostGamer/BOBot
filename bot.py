import os
import asyncio
import random
from datetime import datetime, date, time, timedelta, timezone

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands

from zoneinfo import ZoneInfo

# ---------- CONFIG ----------
TZ = ZoneInfo("Europe/Budapest")

TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = os.getenv("DB_PATH", "boba.sqlite3")

REPORT_CHANNEL_ID = int(os.getenv("REPORT_CHANNEL_ID", "0"))
LEADERBOARD_LIMIT_DEFAULT = int(os.getenv("LEADERBOARD_LIMIT", "10"))

# Chat pontozás: 1 pontozás / user / perc
CHAT_XP_MIN = int(os.getenv("CHAT_XP_MIN", "5"))
CHAT_XP_MAX = int(os.getenv("CHAT_XP_MAX", "25"))
CHAT_COOLDOWN_SEC = int(os.getenv("CHAT_COOLDOWN_SEC", "60"))

# Voice pontozás: 1 pontozás / user / perc, ha voice-ban van
VOICE_XP_MIN = int(os.getenv("VOICE_XP_MIN", "20"))
VOICE_XP_MAX = int(os.getenv("VOICE_XP_MAX", "50"))
VOICE_TICK_SEC = int(os.getenv("VOICE_TICK_SEC", "60"))  # percenként fut

# ---------- DB ----------
CREATE_SQL = """
CREATE TABLE IF NOT EXISTS points_total (
  guild_id INTEGER NOT NULL,
  user_id  INTEGER NOT NULL,
  points   INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS points_daily (
  guild_id INTEGER NOT NULL,
  user_id  INTEGER NOT NULL,
  day      TEXT NOT NULL,              -- YYYY-MM-DD (Europe/Budapest szerint)
  points   INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (guild_id, user_id, day)
);

CREATE TABLE IF NOT EXISTS blocked_users (
  guild_id INTEGER NOT NULL,
  user_id  INTEGER NOT NULL,
  reason   TEXT,
  PRIMARY KEY (guild_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_points_daily_day ON points_daily (guild_id, day);
"""

UPSERT_TOTAL_DELTA = """
INSERT INTO points_total (guild_id, user_id, points)
VALUES (?, ?, ?)
ON CONFLICT(guild_id, user_id) DO UPDATE SET points = points + excluded.points;
"""

UPSERT_DAILY_DELTA = """
INSERT INTO points_daily (guild_id, user_id, day, points)
VALUES (?, ?, ?, ?)
ON CONFLICT(guild_id, user_id, day) DO UPDATE SET points = points + excluded.points;
"""

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(CREATE_SQL)
        await db.commit()

def day_iso_hu(d: date | None = None) -> str:
    if d is None:
        d = datetime.now(TZ).date()
    return d.isoformat()

async def is_blocked(guild_id: int, user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT 1 FROM blocked_users WHERE guild_id=? AND user_id=?;",
            (guild_id, user_id),
        ) as cur:
            return (await cur.fetchone()) is not None

async def set_blocked(guild_id: int, user_id: int, blocked: bool, reason: str | None = None):
    async with aiosqlite.connect(DB_PATH) as db:
        if blocked:
            await db.execute(
                "INSERT INTO blocked_users (guild_id, user_id, reason) VALUES (?, ?, ?) "
                "ON CONFLICT(guild_id, user_id) DO UPDATE SET reason=excluded.reason;",
                (guild_id, user_id, reason),
            )
        else:
            await db.execute(
                "DELETE FROM blocked_users WHERE guild_id=? AND user_id=?;",
                (guild_id, user_id),
            )
        await db.commit()

async def add_points_delta(guild_id: int, user_id: int, delta: int, day_iso: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(UPSERT_TOTAL_DELTA, (guild_id, user_id, delta))
        await db.execute(UPSERT_DAILY_DELTA, (guild_id, user_id, day_iso, delta))
        await db.commit()

async def get_total(guild_id: int, user_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT points FROM points_total WHERE guild_id=? AND user_id=?;",
            (guild_id, user_id),
        ) as cur:
            row = await cur.fetchone()
            return int(row[0]) if row else 0

async def get_last_7_days(guild_id: int, user_id: int) -> int:
    today = datetime.now(TZ).date()
    start = today - timedelta(days=6)
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT COALESCE(SUM(points), 0)
            FROM points_daily
            WHERE guild_id=? AND user_id=? AND day BETWEEN ? AND ?;
            """,
            (guild_id, user_id, start.isoformat(), today.isoformat()),
        ) as cur:
            row = await cur.fetchone()
            return int(row[0]) if row and row[0] is not None else 0

async def leaderboard_total(guild_id: int, limit: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT user_id, points
            FROM points_total
            WHERE guild_id=?
            ORDER BY points DESC
            LIMIT ?;
            """,
            (guild_id, limit),
        ) as cur:
            return await cur.fetchall()

async def leaderboard_day(guild_id: int, day_iso: str, limit: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT user_id, points
            FROM points_daily
            WHERE guild_id=? AND day=?
            ORDER BY points DESC
            LIMIT ?;
            """,
            (guild_id, day_iso, limit),
        ) as cur:
            return await cur.fetchall()

async def leaderboard_last_7(guild_id: int, limit: int):
    today = datetime.now(TZ).date()
    start = today - timedelta(days=6)
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT user_id, COALESCE(SUM(points),0) AS p
            FROM points_daily
            WHERE guild_id=? AND day BETWEEN ? AND ?
            GROUP BY user_id
            ORDER BY p DESC
            LIMIT ?;
            """,
            (guild_id, start.isoformat(), today.isoformat(), limit),
        ) as cur:
            return await cur.fetchall()

# ---------- BOT ----------
intents = discord.Intents.default()
intents.guilds = True
intents.messages = True
intents.voice_states = True  # voice perces pontozáshoz

bot = commands.Bot(command_prefix="!", intents=intents)

_last_chat_award = {}   # (guild_id,user_id) -> last_epoch_sec
_last_voice_min = {}    # (guild_id,user_id) -> last_awarded_minute_index (UTC minute)

def utc_minute_index() -> int:
    # pl. 2026-01-29 15:04:xx UTC -> egy monoton "perc index"
    now = datetime.now(timezone.utc)
    return int(now.timestamp() // 60)

async def resolve_user(guild: discord.Guild, user_id: int) -> discord.abc.User:
    m = guild.get_member(user_id)
    if m:
        return m
    try:
        return await bot.fetch_user(user_id)
    except Exception:
        return discord.Object(id=user_id)  # type: ignore

def fmt_line(i: int, member: discord.abc.User, points: int) -> str:
    return f"**{i}.** {member.mention} — **{points}** bobagyöngy"

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (id={bot.user.id})")
    try:
        synced = await bot.tree.sync()
        print(f"Slash commands synced: {len(synced)}")
    except Exception as e:
        print("Slash sync failed:", e)

@bot.event
async def on_message(message: discord.Message):
    if message.guild is None or message.author.bot:
        return

    guild_id = message.guild.id
    user_id = message.author.id

    if await is_blocked(guild_id, user_id):
        return

    now_utc = datetime.now(timezone.utc).timestamp()
    key = (guild_id, user_id)
    last = _last_chat_award.get(key, 0)

    if now_utc - last < CHAT_COOLDOWN_SEC:
        return

    _last_chat_award[key] = now_utc
    gained = random.randint(CHAT_XP_MIN, CHAT_XP_MAX)
    await add_points_delta(guild_id, user_id, gained, day_iso_hu())

# ---------- SLASH COMMANDS ----------
def require_manage_guild():
    return app_commands.checks.has_permissions(manage_guild=True)

@bot.tree.command(name="pont", description="Saját vagy más felhasználó bobagyöngy pontjai (összesen + utolsó 7 nap).")
@app_commands.describe(user="Ha megadod, annak a felhasználónak mutatja.")
async def pont(interaction: discord.Interaction, user: discord.Member | None = None):
    await interaction.response.defer(ephemeral=True)

    if interaction.guild is None:
        return await interaction.followup.send("Ez csak szerveren működik.", ephemeral=True)

    target = user or interaction.user
    total = await get_total(interaction.guild.id, target.id)
    last7 = await get_last_7_days(interaction.guild.id, target.id)

    await interaction.followup.send(
        f"{target.mention}\nÖsszesen: **{total}** bobagyöngy\nUtolsó 7 nap: **{last7}** bobagyöngy",
        ephemeral=True,
    )

@bot.tree.command(name="ranglista", description="Teljes ranglista (összpont).")
@app_commands.describe(limit="Hány helyet listázzon (max 25).")
async def ranglista(interaction: discord.Interaction, limit: int = LEADERBOARD_LIMIT_DEFAULT):
    await interaction.response.defer()

    if interaction.guild is None:
        return await interaction.followup.send("Ez csak szerveren működik.")

    limit = max(1, min(25, limit))
    rows = await leaderboard_total(interaction.guild.id, limit)
    if not rows:
        return await interaction.followup.send("Még nincs ranglista adat.")

    lines = []
    for i, (uid, pts) in enumerate(rows, start=1):
        u = await resolve_user(interaction.guild, int(uid))
        lines.append(fmt_line(i, u, int(pts)))

    await interaction.followup.send("**🏆 Ranglista (összes):**\n" + "\n".join(lines))

@bot.tree.command(name="heti", description="Heti ranglista (utolsó 7 nap).")
@app_commands.describe(limit="Hány helyet listázzon (max 25).")
async def heti(interaction: discord.Interaction, limit: int = LEADERBOARD_LIMIT_DEFAULT):
    await interaction.response.defer()

    if interaction.guild is None:
        return await interaction.followup.send("Ez csak szerveren működik.")

    limit = max(1, min(25, limit))
    rows = await leaderboard_last_7(interaction.guild.id, limit)
    if not rows:
        return await interaction.followup.send("Még nincs heti adat.")

    lines = []
    for i, (uid, pts) in enumerate(rows, start=1):
        u = await resolve_user(interaction.guild, int(uid))
        lines.append(fmt_line(i, u, int(pts)))

    await interaction.followup.send("**📅 Heti ranglista:**\n" + "\n".join(lines))

@bot.tree.command(name="tilt", description="Letilt egy felhasználót a bobagyöngy játékból (nem kap pontot).")
@require_manage_guild()
@app_commands.describe(user="A letiltandó felhasználó", reason="Opcionális indok")
async def tilt(interaction: discord.Interaction, user: discord.Member, reason: str | None = None):
    await interaction.response.defer(ephemeral=True)
    if interaction.guild is None:
        return await interaction.followup.send("Ez csak szerveren működik.", ephemeral=True)
    await set_blocked(interaction.guild.id, user.id, True, reason)
    await interaction.followup.send(f"{user.mention} letiltva. {('Indok: ' + reason) if reason else ''}", ephemeral=True)

@bot.tree.command(name="enged", description="Feloldja a tiltást (újra kaphat pontot).")
@require_manage_guild()
@app_commands.describe(user="A felhasználó")
async def enged(interaction: discord.Interaction, user: discord.Member):
    await interaction.response.defer(ephemeral=True)
    if interaction.guild is None:
        return await interaction.followup.send("Ez csak szerveren működik.", ephemeral=True)
    await set_blocked(interaction.guild.id, user.id, False, None)
    await interaction.followup.send(f"{user.mention} tiltása feloldva.", ephemeral=True)

@bot.tree.command(name="pontallit", description="Beállítja a felhasználó összpontját (admin).")
@require_manage_guild()
@app_commands.describe(user="A felhasználó", osszeg="Új összpont (lehet 0 is)")
async def pontallit(interaction: discord.Interaction, user: discord.Member, osszeg: int):
    await interaction.response.defer(ephemeral=True)
    if interaction.guild is None:
        return await interaction.followup.send("Ez csak szerveren működik.", ephemeral=True)

    current = await get_total(interaction.guild.id, user.id)
    delta = osszeg - current
    await add_points_delta(interaction.guild.id, user.id, delta, day_iso_hu())
    await interaction.followup.send(f"{user.mention} új összpontja: **{osszeg}** (delta: {delta:+d})", ephemeral=True)

@bot.tree.command(name="pontadd", description="Hozzáad/levon pontot (admin).")
@require_manage_guild()
@app_commands.describe(user="A felhasználó", delta="Pl. 200 vagy -50")
async def pontadd(interaction: discord.Interaction, user: discord.Member, delta: int):
    await interaction.response.defer(ephemeral=True)
    if interaction.guild is None:
        return await interaction.followup.send("Ez csak szerveren működik.", ephemeral=True)

    await add_points_delta(interaction.guild.id, user.id, delta, day_iso_hu())
    new_total = await get_total(interaction.guild.id, user.id)
    await interaction.followup.send(f"{user.mention} módosítva (delta: {delta:+d}). Új összpont: **{new_total}**", ephemeral=True)

# ---------- DAILY REPORT ----------
async def seconds_until_next_midnight_hu() -> float:
    now = datetime.now(TZ)
    tomorrow = now.date() + timedelta(days=1)
    next_midnight = datetime.combine(tomorrow, time(0, 0), tzinfo=TZ)
    return max((next_midnight - now).total_seconds(), 1.0)

async def daily_report_loop():
    await bot.wait_until_ready()
    if REPORT_CHANNEL_ID == 0:
        print("REPORT_CHANNEL_ID nincs beállítva, napi jelentés kikapcsolva.")
        return

    while not bot.is_closed():
        await asyncio.sleep(await seconds_until_next_midnight_hu())

        try:
            channel = bot.get_channel(REPORT_CHANNEL_ID) or await bot.fetch_channel(REPORT_CHANNEL_ID)
            guild = getattr(channel, "guild", None)
            if guild is None:
                continue

            yesterday = datetime.now(TZ).date() - timedelta(days=1)
            d_iso = day_iso_hu(yesterday)

            rows = await leaderboard_day(guild.id, d_iso, limit=LEADERBOARD_LIMIT_DEFAULT)
            if not rows:
                await channel.send(f"**🧋 Napi jelentés ({d_iso})**\nNem született bobagyöngy tegnap.")
                continue

            lines = []
            for i, (uid, pts) in enumerate(rows, start=1):
                u = await resolve_user(guild, int(uid))
                lines.append(fmt_line(i, u, int(pts)))

            await channel.send(f"**🧋 Napi jelentés ({d_iso}) — Top {len(rows)}**\n" + "\n".join(lines))

        except Exception as e:
            print("Daily report error:", e)

# ---------- VOICE POINTS ----------
async def voice_points_loop():
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            now_min = utc_minute_index()
            for guild in bot.guilds:
                for member in guild.members:
                    if member.bot:
                        continue
                    if member.voice is None or member.voice.channel is None:
                        continue
                    if await is_blocked(guild.id, member.id):
                        continue

                    key = (guild.id, member.id)
                    last_min = _last_voice_min.get(key)
                    if last_min == now_min:
                        continue

                    _last_voice_min[key] = now_min
                    gained = random.randint(VOICE_XP_MIN, VOICE_XP_MAX)
                    await add_points_delta(guild.id, member.id, gained, day_iso_hu())

        except Exception as e:
            print("Voice loop error:", e)

        await asyncio.sleep(VOICE_TICK_SEC)

async def main():
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN nincs beállítva env var-ként.")
    await init_db()
    bot.loop.create_task(daily_report_loop())
    bot.loop.create_task(voice_points_loop())
    await bot.start(TOKEN)

if __name__ == "__main__":
    asyncio.run(main())
