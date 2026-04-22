import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from difflib import SequenceMatcher
from typing import Optional

import discord
from discord.ext import commands, tasks


# =========================
# CONFIG
# =========================
TOKEN = "MTQ4NzA3NDI3MjU1MDU4ODQ4Ng.GR8PtI.D-DvyrGqGLnL4bhALQmF4wM9YFWyBdcNHZ5chk"

GUILD_ID = 1485928345601314827
MONITORED_CHANNEL_ID = 1487067887666462831
DRIVER_LIST_CHANNEL_ID = 1488125192357285928
REPORT_CHANNEL_ID = 1487067887666462831
MONITORED_ROLE_ID = 1487066060170461396

DRIVER_LIST_HISTORY_LIMIT = 100

MEMBER_ALIASES = {
    # Discord member ID: ["NAME FROM LIST", "ANOTHER NAME FROM LIST"],
}

DAILY_REPORT_HOUR = 15
DAILY_REPORT_MINUTE = 0

try:
    from zoneinfo import ZoneInfo

    LOCAL_TZ = ZoneInfo("Europe/Bucharest")
except Exception:
    LOCAL_TZ = timezone(timedelta(hours=2))


# =========================
# INTENTS
# =========================
intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True

bot = commands.Bot(
    command_prefix=commands.when_mentioned,
    intents=intents,
)

last_daily_report_key = None


@dataclass
class DriverListAnalysis:
    message: Optional[discord.Message]
    submitted_names: list[str]
    scheduled_members: list[discord.Member]
    unmatched_names: list[str]
    error: Optional[str] = None


@dataclass
class CheckResult:
    missing_members: list[discord.Member]
    scheduled_members: list[discord.Member]
    scanned_messages: int
    image_messages: int
    driver_list_analysis: DriverListAnalysis


# =========================
# HELPERS
# =========================
def get_today_bounds() -> tuple[datetime, datetime]:
    now_local = datetime.now(LOCAL_TZ)
    start_local = datetime.combine(now_local.date(), time.min, tzinfo=LOCAL_TZ)
    end_local = datetime.combine(now_local.date(), time.max, tzinfo=LOCAL_TZ)
    return start_local, end_local


def get_today_start_utc() -> datetime:
    start_local, _ = get_today_bounds()
    return start_local.astimezone(timezone.utc)


def normalize_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value or "")
    normalized = "".join(char for char in normalized if not unicodedata.combining(char))
    normalized = normalized.upper()
    normalized = re.sub(r"[^A-Z0-9]+", " ", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def tokenize_text(value: str) -> list[str]:
    return [token for token in normalize_text(value).split() if token]


def get_image_attachments(message: discord.Message) -> list[discord.Attachment]:
    image_attachments = []

    for attachment in message.attachments:
        content_type = (attachment.content_type or "").lower()
        filename = (attachment.filename or "").lower()

        if content_type.startswith("image/"):
            image_attachments.append(attachment)
            continue

        if filename.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff")):
            image_attachments.append(attachment)

    return image_attachments


def is_image_attachment(message: discord.Message) -> bool:
    return bool(get_image_attachments(message))


def get_text_attachments(message: discord.Message) -> list[discord.Attachment]:
    text_attachments = []

    for attachment in message.attachments:
        content_type = (attachment.content_type or "").lower()
        filename = (attachment.filename or "").lower()

        if content_type.startswith("text/"):
            text_attachments.append(attachment)
            continue

        if filename.endswith((".txt", ".csv")):
            text_attachments.append(attachment)

    return text_attachments


def decode_text_bytes(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "utf-16", "cp1252", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue

    return data.decode("utf-8", errors="replace")


def clean_driver_name(value: str) -> str:
    cleaned = value.strip()
    cleaned = re.sub(r"^[\-\*\u2022]+\s*", "", cleaned)
    cleaned = re.sub(r"^\d+[\.\)\-:]\s*", "", cleaned)
    cleaned = re.sub(r"\([^)]*\)", "", cleaned)
    cleaned = re.sub(r"\[[^\]]*\]", "", cleaned)
    cleaned = re.sub(r"\b\d{1,2}[:.]\d{2}\b", "", cleaned)
    cleaned = re.sub(r"\b\d+\b", "", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned.strip(" -,\t")


def parse_driver_names(raw_text: str) -> list[str]:
    ignored_single_words = {
        "DRIVER",
        "DRIVERS",
        "LIST",
        "TODAY",
        "SOFER",
        "SOFERI",
        "LISTA",
    }

    names = []
    seen = set()

    for raw_line in raw_text.splitlines():
        if not raw_line.strip():
            continue

        for segment in re.split(r"[;,|/]+", raw_line):
            cleaned = clean_driver_name(segment)
            normalized = normalize_text(cleaned)

            if not normalized:
                continue

            if normalized in ignored_single_words:
                continue

            if normalized not in seen:
                seen.add(normalized)
                names.append(cleaned)

    return names


def get_member_name_candidates(member: discord.Member) -> set[str]:
    candidates = {
        member.display_name or "",
        member.global_name or "",
        member.name or "",
    }

    extra_aliases = MEMBER_ALIASES.get(member.id, [])
    candidates.update(extra_aliases)
    return {candidate for candidate in candidates if candidate}


def build_member_alias_map(monitored_members: list[discord.Member]) -> dict[int, list[str]]:
    token_counts: dict[str, int] = {}
    raw_aliases: dict[int, set[str]] = {}

    for member in monitored_members:
        member_aliases = get_member_name_candidates(member)
        raw_aliases[member.id] = member_aliases

        for alias in member_aliases:
            for token in tokenize_text(alias):
                if len(token) >= 4:
                    token_counts[token] = token_counts.get(token, 0) + 1

    alias_map: dict[int, list[str]] = {}

    for member in monitored_members:
        aliases: set[str] = set()

        for raw_alias in raw_aliases[member.id]:
            normalized_alias = normalize_text(raw_alias)
            if not normalized_alias:
                continue

            aliases.add(normalized_alias)

            for token in normalized_alias.split():
                if len(token) >= 4 and token_counts.get(token) == 1:
                    aliases.add(token)

        alias_map[member.id] = sorted(
            aliases,
            key=lambda value: (-len(value.split()), -len(value), value),
        )

    return alias_map


def score_alias_against_name(alias: str, submitted_name: str) -> float:
    if not alias or not submitted_name:
        return 0.0

    if alias == submitted_name:
        return 1.0

    padded_alias = f" {alias} "
    padded_name = f" {submitted_name} "
    if padded_alias in padded_name or padded_name in padded_alias:
        return 0.98

    alias_tokens = alias.split()
    submitted_tokens = submitted_name.split()
    alias_token_set = set(alias_tokens)
    submitted_token_set = set(submitted_tokens)
    common_tokens = alias_token_set.intersection(submitted_token_set)

    if alias_token_set == submitted_token_set:
        return 0.97

    if alias_token_set.issubset(submitted_token_set) or submitted_token_set.issubset(alias_token_set):
        if common_tokens:
            return 0.95

    if len(common_tokens) >= 2:
        return 0.90

    if len(alias_tokens) >= 2 and len(submitted_tokens) >= 2 and alias_tokens[0] == submitted_tokens[0]:
        alias_second = alias_tokens[1]
        submitted_second = submitted_tokens[1]

        if (
            alias_second.startswith(submitted_second)
            or submitted_second.startswith(alias_second)
            or alias_second[:1] == submitted_second[:1]
        ):
            return 0.88

    if len(alias_tokens) == 1 and len(submitted_tokens) == 1:
        if alias_tokens[0] == submitted_tokens[0] and len(alias_tokens[0]) >= 4:
            return 0.90

    similarity = SequenceMatcher(None, alias, submitted_name).ratio()
    if similarity >= 0.92:
        return similarity

    if similarity >= 0.86 and alias_tokens and submitted_tokens:
        if alias_tokens[0][:1] == submitted_tokens[0][:1]:
            return similarity

    return 0.0


def match_submitted_names_to_members(
    monitored_members: list[discord.Member],
    submitted_names: list[str],
) -> tuple[list[discord.Member], list[str]]:
    alias_map = build_member_alias_map(monitored_members)
    matched_members = []
    matched_member_ids = set()
    unmatched_names = []

    normalized_names = [
        (original_name, normalize_text(original_name))
        for original_name in submitted_names
        if normalize_text(original_name)
    ]

    for original_name, normalized_name in normalized_names:
        best_member = None
        best_score = 0.0

        for member in monitored_members:
            if member.id in matched_member_ids:
                continue

            aliases = alias_map.get(member.id, [])
            score = max(
                (score_alias_against_name(alias, normalized_name) for alias in aliases),
                default=0.0,
            )

            if score > best_score:
                best_score = score
                best_member = member

        if best_member is not None and best_score >= 0.86:
            matched_members.append(best_member)
            matched_member_ids.add(best_member.id)
        else:
            unmatched_names.append(original_name)

    return matched_members, unmatched_names


def build_name_preview(names: list[str], max_items: int = 8) -> str:
    if not names:
        return ""

    preview = ", ".join(names[:max_items])
    if len(names) > max_items:
        return f"{preview}, and {len(names) - max_items} more"
    return preview


async def extract_driver_list_text(message: discord.Message) -> str:
    parts = []

    if message.content.strip():
        parts.append(message.content.strip())

    for attachment in get_text_attachments(message):
        raw_bytes = await attachment.read()
        text = decode_text_bytes(raw_bytes).strip()
        if text:
            parts.append(text)

    return "\n".join(parts).strip()


async def get_monitored_members(guild: discord.Guild) -> list[discord.Member]:
    role = guild.get_role(MONITORED_ROLE_ID)
    if role is None:
        raise ValueError(f"Role with ID {MONITORED_ROLE_ID} was not found.")

    members = []
    async for member in guild.fetch_members(limit=None):
        if not member.bot and role in member.roles:
            members.append(member)

    members.sort(key=lambda member: normalize_text(member.display_name))
    return members


async def get_members_who_posted_today(
    channel: discord.TextChannel,
) -> tuple[set[int], int, int]:
    start_utc = get_today_start_utc()

    authors_with_photo = set()
    scanned_messages = 0
    image_messages = 0

    async for message in channel.history(limit=None, after=start_utc, oldest_first=True):
        scanned_messages += 1

        if message.author.bot:
            continue

        if not is_image_attachment(message):
            continue

        image_messages += 1
        authors_with_photo.add(message.author.id)

    return authors_with_photo, scanned_messages, image_messages


async def find_today_driver_list_message(channel: discord.TextChannel) -> Optional[discord.Message]:
    start_utc = get_today_start_utc()

    async for message in channel.history(limit=DRIVER_LIST_HISTORY_LIMIT, after=start_utc, oldest_first=False):
        if message.author.bot:
            continue

        if message.content.strip() or get_text_attachments(message):
            return message

    return None


async def analyze_driver_list(
    monitored_members: list[discord.Member],
    driver_list_channel: discord.TextChannel,
) -> DriverListAnalysis:
    driver_list_message = await find_today_driver_list_message(driver_list_channel)
    if driver_list_message is None:
        return DriverListAnalysis(
            message=None,
            submitted_names=[],
            scheduled_members=[],
            unmatched_names=[],
            error=(
                f"I could not find any driver list message in {driver_list_channel.mention} "
                "for today."
            ),
        )

    list_text = await extract_driver_list_text(driver_list_message)
    submitted_names = parse_driver_names(list_text)

    if not submitted_names:
        return DriverListAnalysis(
            message=driver_list_message,
            submitted_names=[],
            scheduled_members=[],
            unmatched_names=[],
            error=(
                "I found today's driver list message, but I could not extract any names from it. "
                "Please post one name per line or separate names with commas."
            ),
        )

    scheduled_members, unmatched_names = match_submitted_names_to_members(
        monitored_members,
        submitted_names,
    )

    if not scheduled_members:
        return DriverListAnalysis(
            message=driver_list_message,
            submitted_names=submitted_names,
            scheduled_members=[],
            unmatched_names=unmatched_names,
            error=(
                "I found today's driver list, but I could not match any listed names to the monitored role members. "
                "Fill in MEMBER_ALIASES for names that appear differently in Discord."
            ),
        )

    return DriverListAnalysis(
        message=driver_list_message,
        submitted_names=submitted_names,
        scheduled_members=scheduled_members,
        unmatched_names=unmatched_names,
    )


async def find_missing_members(
    guild: discord.Guild,
    monitored_channel: discord.TextChannel,
    driver_list_channel: discord.TextChannel,
) -> CheckResult:
    monitored_members = await get_monitored_members(guild)
    driver_list_analysis = await analyze_driver_list(monitored_members, driver_list_channel)
    authors_with_photo, scanned_messages, image_messages = await get_members_who_posted_today(
        monitored_channel
    )

    if driver_list_analysis.error:
        return CheckResult(
            missing_members=[],
            scheduled_members=[],
            scanned_messages=scanned_messages,
            image_messages=image_messages,
            driver_list_analysis=driver_list_analysis,
        )

    missing_members = [
        member
        for member in driver_list_analysis.scheduled_members
        if member.id not in authors_with_photo
    ]

    return CheckResult(
        missing_members=missing_members,
        scheduled_members=driver_list_analysis.scheduled_members,
        scanned_messages=scanned_messages,
        image_messages=image_messages,
        driver_list_analysis=driver_list_analysis,
    )


def build_report_message(
    date_label: str,
    monitored_channel: discord.TextChannel,
    driver_list_channel: discord.TextChannel,
    result: CheckResult,
) -> str:
    driver_list_message = result.driver_list_analysis.message
    driver_list_link = driver_list_message.jump_url if driver_list_message else "unavailable"

    lines = [
        f"**Daily Photo Report {date_label}**",
        f"Photo channel: {monitored_channel.mention}",
        f"Driver list channel: {driver_list_channel.mention}",
        f"Messages checked today: **{result.scanned_messages}**",
        f"Messages with images: **{result.image_messages}**",
    ]

    if result.driver_list_analysis.error:
        lines.extend(
            [
                f"Driver list message: {driver_list_link}",
                "",
                f"I could not complete the driver-list check: {result.driver_list_analysis.error}",
            ]
        )

        if result.driver_list_analysis.submitted_names:
            lines.append(
                f"Names found in the message: `{build_name_preview(result.driver_list_analysis.submitted_names)}`"
            )

        if result.driver_list_analysis.unmatched_names:
            lines.append(
                f"Unmatched names: `{build_name_preview(result.driver_list_analysis.unmatched_names)}`"
            )

        return "\n".join(lines)

    lines.extend(
        [
            f"Driver list message: {driver_list_link}",
            f"Drivers listed for today: **{len(result.driver_list_analysis.submitted_names)}**",
            f"Drivers matched to Discord members: **{len(result.scheduled_members)}**",
            f"Matched drivers who already sent a photo: **{len(result.scheduled_members) - len(result.missing_members)}**",
        ]
    )

    if result.driver_list_analysis.unmatched_names:
        lines.append(
            f"Unmatched names from the list: `{build_name_preview(result.driver_list_analysis.unmatched_names)}`"
        )

    if result.missing_members:
        mentions = " ".join(member.mention for member in result.missing_members[:50])
        extra = ""

        if len(result.missing_members) > 50:
            extra = f"\n... and {len(result.missing_members) - 50} more people."

        lines.extend(
            [
                f"Drivers from today's list who have NOT sent a photo: **{len(result.missing_members)}**",
                "",
                mentions,
                f"Please send your photo for today.{extra}",
            ]
        )
        return "\n".join(lines)

    lines.append("Everyone from today's driver list has sent a photo. OK")
    return "\n".join(lines)


async def send_daily_report():
    guild = bot.get_guild(GUILD_ID)
    if guild is None:
        print("Server not found. Check GUILD_ID.")
        return

    monitored_channel = guild.get_channel(MONITORED_CHANNEL_ID)
    driver_list_channel = guild.get_channel(DRIVER_LIST_CHANNEL_ID)
    report_channel = guild.get_channel(REPORT_CHANNEL_ID)

    if not isinstance(monitored_channel, discord.TextChannel):
        print("Monitored channel is not valid.")
        return

    if not isinstance(driver_list_channel, discord.TextChannel):
        print("Driver list channel is not valid.")
        return

    if not isinstance(report_channel, discord.TextChannel):
        print("Report channel is not valid.")
        return

    try:
        result = await find_missing_members(
            guild,
            monitored_channel,
            driver_list_channel,
        )
    except Exception as exc:
        print(f"Daily report error: {exc}")
        return

    start_local, _ = get_today_bounds()
    date_label = start_local.strftime("%d.%m.%Y")

    content = build_report_message(
        date_label=date_label,
        monitored_channel=monitored_channel,
        driver_list_channel=driver_list_channel,
        result=result,
    )

    await report_channel.send(
        content,
        allowed_mentions=discord.AllowedMentions(users=True),
    )


# =========================
# EVENTS
# =========================
@bot.event
async def on_ready():
    print(f"Bot connected as {bot.user} (ID: {bot.user.id})")

    guild = bot.get_guild(GUILD_ID)
    if guild is not None:
        try:
            role = guild.get_role(MONITORED_ROLE_ID)
            if role is not None:
                count = 0
                async for member in guild.fetch_members(limit=None):
                    if not member.bot and role in member.roles:
                        count += 1
                print(f"Monitored members found: {count}")
            else:
                print("Monitored role was not found.")
        except Exception as exc:
            print(f"Member check error: {exc}")

    try:
        guild_obj = discord.Object(id=GUILD_ID)
        synced = await bot.tree.sync(guild=guild_obj)
        print(f"Slash commands synced: {len(synced)}")
    except Exception as exc:
        print(f"Slash command sync error: {exc}")

    if not daily_report_loop.is_running():
        daily_report_loop.start()


# =========================
# TASK LOOP
# =========================
@tasks.loop(minutes=1)
async def daily_report_loop():
    global last_daily_report_key

    now_local = datetime.now(LOCAL_TZ)
    today_key = now_local.strftime("%Y-%m-%d")

    if (
        now_local.hour == DAILY_REPORT_HOUR
        and now_local.minute == DAILY_REPORT_MINUTE
        and last_daily_report_key != today_key
    ):
        await send_daily_report()
        last_daily_report_key = today_key


@daily_report_loop.before_loop
async def before_daily_report_loop():
    await bot.wait_until_ready()


# =========================
# SLASH COMMAND
# =========================
@bot.tree.command(
    name="check_photos",
    description="Check who is in today's driver list but has not sent a photo.",
    guild=discord.Object(id=GUILD_ID),
)
async def check_photos(interaction: discord.Interaction):
    try:
        await interaction.response.defer(thinking=True)

        guild = interaction.guild
        if guild is None:
            await interaction.followup.send("This command can only be used inside a server.")
            return

        monitored_channel = guild.get_channel(MONITORED_CHANNEL_ID)
        driver_list_channel = guild.get_channel(DRIVER_LIST_CHANNEL_ID)

        if not isinstance(monitored_channel, discord.TextChannel):
            await interaction.followup.send("The monitored photo channel is not valid.")
            return

        if not isinstance(driver_list_channel, discord.TextChannel):
            await interaction.followup.send("The driver list channel is not valid.")
            return

        result = await find_missing_members(
            guild,
            monitored_channel,
            driver_list_channel,
        )

        start_local, _ = get_today_bounds()
        date_label = start_local.strftime("%d.%m.%Y")

        content = build_report_message(
            date_label=date_label,
            monitored_channel=monitored_channel,
            driver_list_channel=driver_list_channel,
            result=result,
        )

        await interaction.followup.send(
            content,
            allowed_mentions=discord.AllowedMentions(users=True),
        )

    except Exception as exc:
        print(f"/check_photos error: {exc}")
        try:
            if interaction.response.is_done():
                await interaction.followup.send(f"An error occurred: {exc}")
            else:
                await interaction.response.send_message(f"An error occurred: {exc}", ephemeral=True)
        except Exception as inner_exc:
            print(f"Failed to send the error message: {inner_exc}")


# =========================
# START
# =========================
if not TOKEN or TOKEN == "PUNE_AICI_TOKENUL_TAU_NOU":
    raise RuntimeError("You did not set the bot token in TOKEN.")

try:
    bot.run(TOKEN)
except Exception as exc:
    print(f"Bot startup error: {exc}")
    input("Press Enter to close...")
