"""Direct messages before a minister slot.

Leads are whole minutes in ``minister_reminder_leads``. The table starts with
one row, 15. Each lead sends one DM. The instant is the UTC date assigned on
that minister day, stored as ``{day} date`` in ``reference``, plus the slot
clock. It is not a prep-day offset. One opt-out covers every governor linked
to that Discord user. Each closed lead is recorded so it is not retried. The
minister log hears about that Discord user once for that day and slot. A
marker whose slot instant is before today's UTC midnight is dropped and not
reconsidered.
"""
import logging
import os
import sqlite3
from datetime import datetime, timezone

import discord
from discord.ext import tasks

from .pimp_my_bot import confirm_timeout, safe_edit_message, theme

logger = logging.getLogger("bot")

SVS_PATH = "db/svs.sqlite"
USERS_PATH = "db/users.sqlite"

MIN_LEAD = 1
MAX_LEAD = 10080
DEFAULT_LEAD = 15

BUTTON_LABEL = "Reminder Leads"
BUTTON_ID = "reminder_leads"
MENU_SENTENCE = "Add or remove a lead, in minutes, before each slot"
ADD_LABEL = "Add lead"
REMOVE_LABEL = "Remove lead"
MINUTES_LABEL = "Minutes"
ADD_PLACEHOLDER = f"A whole number from {MIN_LEAD} through {MAX_LEAD}"
REMOVE_PLACEHOLDER = "A lead that is already listed"
STOP_LABEL = "Stop reminders"
RESUME_LABEL = "Resume"
STOP_ID = "minister_reminder_stop"
RESUME_ID = "minister_reminder_resume"
MEMBER_OFF = "reminders are off"
LINE_OFF = "reminders off"
SET_DENIED = "Only global administrators can change reminder leads."
OPT_DENIED = "Only you can change your reminders."
DUPLICATE = "That lead is already listed. The list was left as it is."
MISSING = "That lead is not listed. The list was left as it is."
REFUSED = "refused"
SKIP = "skip"
SENT = "sent"
CLOSED = "closed"

_bot = None

_DUE_SQL = """
SELECT a.fid, a.appointment_type, a.time, r.context_id, l.minutes
FROM appointments AS a
JOIN minister_reminder_leads AS l
JOIN reference AS r
  ON r.context = a.appointment_type || ' date'
LEFT JOIN minister_reminder_sent AS s
  ON s.appointment_type = a.appointment_type
 AND s.fid = a.fid
 AND s.lead_minutes = l.minutes
 AND s.slot_unix = r.context_id
      + CAST(substr(a.time, 1, 2) AS INTEGER) * 3600
      + CAST(substr(a.time, 4, 2) AS INTEGER) * 60
WHERE r.context_id IS NOT NULL
  AND s.outcome IS NULL
  AND (
        r.context_id
        + CAST(substr(a.time, 1, 2) AS INTEGER) * 3600
        + CAST(substr(a.time, 4, 2) AS INTEGER) * 60
      ) >= ?
  AND (
        r.context_id
        + CAST(substr(a.time, 1, 2) AS INTEGER) * 3600
        + CAST(substr(a.time, 4, 2) AS INTEGER) * 60
        - l.minutes * 60
      ) <= ?
ORDER BY a.appointment_type, a.fid, l.minutes
"""


def date_key(activity_name: str) -> str:
    return f"{activity_name} date"


def read_day_unix(cursor, activity_name: str):
    """Unix midnight assigned on this minister day, or None.

    A miss does not insert a row. This is the stored ``{day} date`` value,
    not a date derived from battle Saturday.
    """
    cursor.execute(
        "SELECT context_id FROM reference WHERE context=?",
        (date_key(activity_name),),
    )
    row = cursor.fetchone()
    if row is None or row[0] is None:
        return None
    return int(row[0])


def slot_unix(day_unix: int, time_slot: str) -> int:
    """UTC instant: that day's stored 00:00:00 plus the slot HH:MM."""
    hour_text, minute_text = str(time_slot).split(":")
    hour = int(hour_text)
    minute = int(minute_text)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(time_slot)
    return int(day_unix) + hour * 3600 + minute * 60


def range_message() -> str:
    return (
        f"Enter a whole number from {MIN_LEAD} through {MAX_LEAD}. "
        "The list was left as it is."
    )


def dm_text(day: str, time_slot: str, slot_unix_value: int) -> str:
    return (
        f"Your {day} slot is at `{time_slot}` UTC. "
        f"Your appointment is coming up: <t:{int(slot_unix_value)}:R>"
    )


def closed_message(nickname, fid, day: str, time_slot: str) -> str:
    name = nickname if nickname else str(fid)
    return f"DMs are closed for {name} ({fid}) on {day} at {time_slot} UTC."


def ensure_schema(conn) -> None:
    """Create the reminder tables. The first creation seeds 15 minutes."""
    existing = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    conn.execute(
        """CREATE TABLE IF NOT EXISTS minister_reminder_leads (
            minutes INTEGER PRIMARY KEY
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS minister_reminder_opt_out (
            discord_id INTEGER PRIMARY KEY
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS minister_reminder_sent (
            appointment_type TEXT NOT NULL,
            fid INTEGER NOT NULL,
            slot_unix INTEGER NOT NULL,
            lead_minutes INTEGER NOT NULL,
            outcome TEXT NOT NULL,
            PRIMARY KEY (appointment_type, fid, slot_unix, lead_minutes)
        )"""
    )
    if "minister_reminder_leads" not in existing:
        conn.execute(
            "INSERT INTO minister_reminder_leads (minutes) VALUES (?)",
            (DEFAULT_LEAD,),
        )
    conn.commit()


def list_leads(conn) -> list[int]:
    ensure_schema(conn)
    return [
        int(row[0])
        for row in conn.execute(
            "SELECT minutes FROM minister_reminder_leads ORDER BY minutes"
        )
    ]


def _valid_lead(minutes) -> bool:
    if isinstance(minutes, bool) or not isinstance(minutes, int):
        return False
    return MIN_LEAD <= minutes <= MAX_LEAD


def add_lead(conn, minutes: int):
    """Add one lead. Return an error sentence, or None when it was added."""
    if not _valid_lead(minutes):
        return range_message()
    ensure_schema(conn)
    row = conn.execute(
        "SELECT 1 FROM minister_reminder_leads WHERE minutes=?",
        (minutes,),
    ).fetchone()
    if row is not None:
        return DUPLICATE
    conn.execute(
        "INSERT INTO minister_reminder_leads (minutes) VALUES (?)",
        (minutes,),
    )
    conn.commit()
    return None


def remove_lead(conn, minutes: int):
    """Remove one lead. Return an error sentence, or None when it was removed."""
    if not _valid_lead(minutes):
        return range_message()
    ensure_schema(conn)
    cur = conn.execute(
        "DELETE FROM minister_reminder_leads WHERE minutes=?",
        (minutes,),
    )
    if cur.rowcount == 0:
        conn.rollback()
        return MISSING
    conn.commit()
    return None


def parse_minutes(text: str) -> int:
    raw = (text or "").strip()
    if not raw.isascii() or not raw.isdigit():
        raise ValueError(range_message())
    value = int(raw)
    if not _valid_lead(value):
        raise ValueError(range_message())
    return value


def set_stopped(conn, discord_id, stopped: bool, actor_id) -> str:
    """Stop or resume reminders for this Discord user.

    The actor has to be that user. Anyone else, including an admin, is refused
    and the row stays as it was.
    """
    if int(actor_id) != int(discord_id):
        return REFUSED
    ensure_schema(conn)
    if stopped:
        conn.execute(
            "INSERT OR IGNORE INTO minister_reminder_opt_out (discord_id) VALUES (?)",
            (int(discord_id),),
        )
    else:
        conn.execute(
            "DELETE FROM minister_reminder_opt_out WHERE discord_id=?",
            (int(discord_id),),
        )
    conn.commit()
    return STOP_LABEL if stopped else RESUME_LABEL


def _is_opted_out(conn, discord_id: int) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM minister_reminder_opt_out WHERE discord_id=?",
            (int(discord_id),),
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _users_discord_id(users, fid: int):
    try:
        row = users.execute(
            "SELECT discord_id FROM users WHERE fid=?",
            (int(fid),),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None or not row[0]:
        return None
    return int(row[0])


def discord_user(svs, users, fid: int):
    """The Discord user ``link_owner`` already resolves for this governor."""
    from .minister_post import link_owner

    try:
        return link_owner(svs, users, int(fid))
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower() and "minister_players" in str(exc).lower():
            return _users_discord_id(users, fid)
        raise


def _nickname(svs, users, fid: int):
    try:
        row = users.execute(
            "SELECT nickname FROM users WHERE fid=?",
            (int(fid),),
        ).fetchone()
    except sqlite3.Error:
        row = None
    if row is not None and row[0]:
        return row[0]
    try:
        row = svs.execute(
            "SELECT nickname FROM minister_players WHERE fid=?",
            (int(fid),),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None or not row[0]:
        return None
    return row[0]


def stopped_member_fids(fids) -> set[int]:
    """Governors on this page whose Discord user has stopped reminders."""
    ids = []
    for value in fids:
        try:
            ids.append(int(value))
        except (TypeError, ValueError):
            continue
    if not ids or not os.path.isfile(SVS_PATH) or not os.path.isfile(USERS_PATH):
        return set()
    try:
        svs = sqlite3.connect(SVS_PATH, timeout=30.0)
        users = sqlite3.connect(USERS_PATH, timeout=30.0)
    except sqlite3.Error:
        return set()
    try:
        stopped = set()
        for fid in ids:
            try:
                owner = discord_user(svs, users, fid)
            except sqlite3.Error:
                continue
            if owner is not None and _is_opted_out(svs, owner):
                stopped.add(fid)
        return stopped
    finally:
        svs.close()
        users.close()


def off_times(svs, users, appointment_type: str) -> set[str]:
    """Slot clocks on this day whose governor has stopped reminders."""
    try:
        rows = svs.execute(
            "SELECT time, fid FROM appointments WHERE appointment_type=?",
            (appointment_type,),
        ).fetchall()
    except sqlite3.Error:
        return set()
    stopped = set()
    for time_slot, fid in rows:
        try:
            owner = discord_user(svs, users, fid)
        except sqlite3.Error:
            continue
        if owner is not None and _is_opted_out(svs, owner):
            stopped.add(str(time_slot))
    return stopped


def _utc_midnight(now: int) -> int:
    """00:00 UTC of the day that contains the loop's clock."""
    moment = int(now)
    return moment - moment % 86400


def drop_stale(conn) -> None:
    """Drop reminder rows whose slot instant is no longer this governor's slot."""
    try:
        names = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    except sqlite3.Error:
        return
    if "minister_reminder_sent" not in names or "appointments" not in names:
        return
    cursor = conn.cursor()
    sent = cursor.execute(
        """SELECT appointment_type, fid, slot_unix, lead_minutes
           FROM minister_reminder_sent"""
    ).fetchall()
    if not sent:
        return
    try:
        booked = cursor.execute(
            "SELECT fid, appointment_type, time FROM appointments"
        ).fetchall()
    except sqlite3.Error:
        return
    live = {}
    for fid, day, time_slot in booked:
        day_unix = read_day_unix(cursor, day)
        if day_unix is None:
            continue
        try:
            live[(day, int(fid))] = slot_unix(day_unix, time_slot)
        except (TypeError, ValueError):
            continue
    stale = [
        (day, int(fid), int(slot_unix_value), int(lead))
        for day, fid, slot_unix_value, lead in sent
        if live.get((day, int(fid))) != int(slot_unix_value)
    ]
    if not stale:
        return
    cursor.executemany(
        """DELETE FROM minister_reminder_sent
           WHERE appointment_type=? AND fid=? AND slot_unix=? AND lead_minutes=?""",
        stale,
    )
    conn.commit()


def drop_before_today(conn, now: int) -> None:
    """Drop markers whose slot instant is before today's UTC midnight.

    A slot at that midnight stays. The delete runs in the database. The due
    query uses this same midnight, so a removed row is not written back.
    """
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            ("minister_reminder_sent",),
        ).fetchone()
    except sqlite3.Error:
        return
    if row is None:
        return
    cur = conn.execute(
        "DELETE FROM minister_reminder_sent WHERE slot_unix < ?",
        (_utc_midnight(now),),
    )
    if cur.rowcount:
        conn.commit()


def _due(conn, now: int) -> list[dict]:
    midnight = _utc_midnight(now)
    try:
        rows = conn.execute(_DUE_SQL, (midnight, int(now))).fetchall()
    except sqlite3.Error:
        return []
    due = []
    for fid, day, time_slot, day_unix, lead in rows:
        try:
            instant = slot_unix(int(day_unix), time_slot)
        except (TypeError, ValueError):
            continue
        if instant < midnight:
            continue
        due.append({
            "fid": int(fid),
            "day": day,
            "time": str(time_slot),
            "instant": instant,
            "lead": int(lead),
            "started": int(now) >= instant,
        })
    return due


def _record(conn, item: dict, outcome: str) -> bool:
    cur = conn.execute(
        """INSERT OR IGNORE INTO minister_reminder_sent
           (appointment_type, fid, slot_unix, lead_minutes, outcome)
           VALUES (?, ?, ?, ?, ?)""",
        (item["day"], item["fid"], item["instant"], item["lead"], outcome),
    )
    conn.commit()
    return cur.rowcount == 1


def _log_channel_id(conn):
    try:
        row = conn.execute(
            "SELECT context_id FROM reference WHERE context=?",
            ("minister log channel",),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None or row[0] is None:
        return None
    return int(row[0])


def _owned_fids(svs, users, discord_id: int) -> list[int]:
    candidates = set()
    try:
        rows = svs.execute(
            "SELECT fid FROM minister_players WHERE discord_id=?",
            (int(discord_id),),
        ).fetchall()
        candidates.update(int(row[0]) for row in rows)
    except sqlite3.Error:
        pass
    try:
        rows = users.execute(
            "SELECT fid FROM users WHERE discord_id=?",
            (int(discord_id),),
        ).fetchall()
        candidates.update(int(row[0]) for row in rows)
    except sqlite3.Error:
        pass
    return [
        fid for fid in candidates
        if discord_user(svs, users, fid) == int(discord_id)
    ]


def _already_closed(svs, users, discord_id, item: dict) -> bool:
    """True when this Discord user already has a closed row for this day and slot."""
    fids = _owned_fids(svs, users, discord_id)
    current = int(item["fid"])
    if current not in fids:
        fids.append(current)
    marks = ",".join("?" for _ in fids)
    row = svs.execute(
        f"""SELECT 1 FROM minister_reminder_sent
            WHERE outcome=?
              AND appointment_type=?
              AND slot_unix=?
              AND fid IN ({marks})
              AND NOT (fid=? AND lead_minutes=?)
            LIMIT 1""",
        (
            CLOSED,
            item["day"],
            item["instant"],
            *fids,
            current,
            int(item["lead"]),
        ),
    ).fetchone()
    return row is not None


async def _log_closed(bot, svs, person, item: dict) -> None:
    nickname = None if person is None else person[1]
    text = closed_message(nickname, item["fid"], item["day"], item["time"])
    channel_id = _log_channel_id(svs)
    if channel_id is None:
        return
    channel = bot.get_channel(channel_id)
    if channel is None:
        return
    await channel.send(text)


def _closed(exc: BaseException) -> bool:
    return isinstance(exc, discord.Forbidden)


async def _deliver(bot, svs, users, item: dict, person, opted: set[int]) -> None:
    if item["started"]:
        _record(svs, item, SKIP)
        return
    discord_id = None if person is None else person[0]
    if discord_id is None:
        _record(svs, item, SKIP)
        return
    if discord_id in opted:
        _record(svs, item, SKIP)
        return
    try:
        user = await bot.fetch_user(discord_id)
        await user.send(
            dm_text(item["day"], item["time"], item["instant"]),
            view=dm_view(False),
        )
    except discord.HTTPException as exc:
        if not _closed(exc):
            raise
        if _record(svs, item, CLOSED):
            if not _already_closed(svs, users, discord_id, item):
                await _log_closed(bot, svs, person, item)
        return
    _record(svs, item, SENT)


def _opted(conn, discord_ids) -> set[int]:
    ids = [int(value) for value in discord_ids if value is not None]
    if not ids:
        return set()
    marks = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT discord_id FROM minister_reminder_opt_out WHERE discord_id IN ({marks})",
        ids,
    ).fetchall()
    return {int(row[0]) for row in rows}


async def run_once(bot, *, now=None, svs=None, users=None) -> None:
    """One pass of the minute loop. Nothing is kept on the bot.

    Markers before today's UTC midnight are deleted here, and the due query
    uses that same midnight. ``--no-dm`` does not skip these messages.
    """
    moment = int(datetime.now(timezone.utc).timestamp()) if now is None else int(now)
    own_svs = svs is None
    own_users = users is None
    if own_svs:
        svs = sqlite3.connect(SVS_PATH, timeout=30.0)
    if own_users:
        users = sqlite3.connect(USERS_PATH, timeout=30.0)
    try:
        ensure_schema(svs)
        drop_before_today(svs, moment)
        drop_stale(svs)
        due = _due(svs, moment)
        roster = {}
        for fid in {item["fid"] for item in due}:
            roster[fid] = (discord_user(svs, users, fid), _nickname(svs, users, fid))
        opted = _opted(svs, [person[0] for person in roster.values()])
        for item in due:
            await _deliver(bot, svs, users, item, roster.get(item["fid"]), opted)
    finally:
        if own_svs:
            svs.close()
        if own_users:
            users.close()


async def _toggle(interaction, stopped: bool) -> None:
    conn = sqlite3.connect(SVS_PATH, timeout=30.0)
    try:
        result = set_stopped(conn, interaction.user.id, stopped, interaction.user.id)
    finally:
        conn.close()
    if result == REFUSED:
        if not interaction.response.is_done():
            await interaction.response.send_message(
                f"{theme.deniedIcon} {OPT_DENIED}",
                ephemeral=True,
            )
        return
    await interaction.response.edit_message(view=dm_view(stopped))


class ReminderDmView(discord.ui.View):
    """Stop reminders, or Resume after this user has stopped."""

    def __init__(self, stopped: bool):
        super().__init__(timeout=None)
        if stopped:
            label, custom_id, turn_on = RESUME_LABEL, RESUME_ID, False
        else:
            label, custom_id, turn_on = STOP_LABEL, STOP_ID, True
        button = discord.ui.Button(
            label=label,
            style=discord.ButtonStyle.secondary,
            custom_id=custom_id,
        )

        async def callback(interaction, _turn=turn_on):
            await _toggle(interaction, _turn)

        button.callback = callback
        self.add_item(button)


def dm_view(stopped: bool) -> ReminderDmView:
    return ReminderDmView(stopped)


def leads_embed(conn, notice=None) -> discord.Embed:
    minutes = list_leads(conn)
    if minutes:
        shown = ", ".join(f"`{value}`" for value in minutes)
        current = f"Current leads: {shown}"
    else:
        current = "No leads. Nothing is queued until a lead is added."
    lead = f"{theme.verifiedIcon} **{notice}**\n\n" if notice else ""
    return discord.Embed(
        title=f"{theme.timeIcon} Reminder Leads",
        description=(
            f"{lead}{current}\n\n"
            f"**{ADD_LABEL}** asks for a whole number of minutes from "
            f"{MIN_LEAD} through {MAX_LEAD}.\n"
            f"**{REMOVE_LABEL}** asks for a lead that is already listed.\n"
            "Each lead sends one direct message before the slot.\n"
            "Removing the last lead queues nothing."
        ),
        color=theme.emColor1,
    )


async def _allow_leads(cog, interaction) -> bool:
    guild = getattr(interaction, "guild", None)
    guild_id = guild.id if guild is not None else None
    _, is_global, _ = await cog.get_admin_permissions(interaction.user.id, guild_id)
    if is_global:
        return True
    await interaction.response.send_message(
        f"{theme.deniedIcon} {SET_DENIED}",
        ephemeral=True,
    )
    return False


class LeadModal(discord.ui.Modal):
    def __init__(self, cog, adding: bool):
        super().__init__(title=ADD_LABEL if adding else REMOVE_LABEL)
        self.cog = cog
        self.adding = adding
        self.minutes = discord.ui.TextInput(
            label=MINUTES_LABEL,
            placeholder=ADD_PLACEHOLDER if adding else REMOVE_PLACEHOLDER,
            required=True,
            max_length=5,
            style=discord.TextStyle.short,
        )
        self.add_item(self.minutes)

    async def on_submit(self, interaction: discord.Interaction):
        if not await _allow_leads(self.cog, interaction):
            return
        try:
            minutes = parse_minutes(self.minutes.value)
        except ValueError as exc:
            await interaction.response.send_message(
                f"{theme.deniedIcon} {exc}",
                ephemeral=True,
            )
            return
        if self.adding:
            error = add_lead(self.cog.svs_conn, minutes)
            notice = f"Added the {minutes}-minute lead."
        else:
            error = remove_lead(self.cog.svs_conn, minutes)
            if error is None and not list_leads(self.cog.svs_conn):
                notice = "Removed the last lead. Nothing is queued."
            else:
                notice = f"Removed the {minutes}-minute lead."
        if error is not None:
            await interaction.response.send_message(
                f"{theme.deniedIcon} {error}",
                ephemeral=True,
            )
            return
        await interaction.response.edit_message(
            embed=leads_embed(self.cog.svs_conn, notice),
            view=LeadsView(self.cog),
        )


class LeadsView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=confirm_timeout())
        self.cog = cog

    @discord.ui.button(label=ADD_LABEL, style=discord.ButtonStyle.secondary, row=0)
    async def add_lead_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _allow_leads(self.cog, interaction):
            return
        await interaction.response.send_modal(LeadModal(self.cog, True))

    @discord.ui.button(label=REMOVE_LABEL, style=discord.ButtonStyle.secondary, row=0)
    async def remove_lead_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _allow_leads(self.cog, interaction):
            return
        await interaction.response.send_modal(LeadModal(self.cog, False))

    @discord.ui.button(
        label="Back",
        style=discord.ButtonStyle.primary,
        emoji=f"{theme.backIcon}",
        row=1,
    )
    async def back_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.show_settings_menu(interaction)


async def open_leads(cog, interaction) -> None:
    if not await _allow_leads(cog, interaction):
        return
    await safe_edit_message(
        interaction,
        embed=leads_embed(cog.svs_conn),
        view=LeadsView(cog),
        content=None,
    )


@tasks.loop(minutes=1)
async def reminder_loop():
    if _bot is None:
        return
    try:
        await run_once(_bot)
    except Exception:
        logger.exception("Minister reminder tick failed")


@reminder_loop.before_loop
async def _wait_until_ready():
    if _bot is not None:
        await _bot.wait_until_ready()


def start(bot) -> None:
    """The schedule cog calls this once. Slot reminders ignore ``--no-dm``."""
    global _bot
    _bot = bot
    for stopped in (False, True):
        bot.add_view(ReminderDmView(stopped))
    if not reminder_loop.is_running():
        reminder_loop.start()


def stop() -> None:
    if reminder_loop.is_running():
        reminder_loop.cancel()
