import asyncio
import math
import os
import uuid
from collections import defaultdict
from datetime import date as _date, datetime

import discord
from discord import app_commands
from discord.ext import commands

from dashboard import refresh_dashboard_for_announcement
from db import execute, executemany, fetchall, fetchone, row_lock
from exporter import schedule_resync
from time_utils import fmt_ride_date, month_ride_dates, parse_month, ride_type_label
from views import get_school
from dotenv import load_dotenv
load_dotenv()

# ─────────────────────────────────────────────────────────────
# Settings
# ─────────────────────────────────────────────────────────────
# Schools that use the monthly availability / assignment system.
SCHOOLS = ["GT", "Emory"]
ADMIN_CHANNEL_ID = int(os.getenv("ADMIN_CHANNEL_ID"))
SERVER_ID = int(os.getenv("SERVER_ID"))


def _school_channel_id(school):
    """Channel for a school's availability dropdown, from
    AVAILABILITY_CHANNEL_ID_<SCHOOL>."""
    v = os.getenv(f"AVAILABILITY_CHANNEL_ID_{school.upper()}")
    return int(v) if v else None


# school -> channel id (None if not configured)
AVAILABILITY_CHANNELS = {s: _school_channel_id(s) for s in SCHOOLS}

# Sunday-service host code -> which schools' drivers are needed. A service held on
# one campus needs the *other* campus's drivers to bring their students over.
HOST_CODE_SCHOOLS = {
    "J": ["GT", "Emory"],   # joint service — drivers from both
    "E": ["GT"],            # Emory-hosted service — GT drivers bring GT students
    "G": ["Emory"],         # GT-hosted service — Emory drivers bring Emory students
}

# Per-school embed identity (emoji + colour)
SCHOOL_STYLE = {
    "GT":    ("🐝", 0xB3A369),   # Georgia Tech gold
    "Emory": ("🦅", 0x012169),   # Emory blue
}

# Discord allows at most 25 options in a single select menu. A month only ever
# has ~8-10 ride occurrences, so one select is always enough; this is a guard.
MAX_OPTIONS = 25


# ─────────────────────────────────────────────────────────────
# Small helpers
# ─────────────────────────────────────────────────────────────
def parse_sunday_hosts(raw: str) -> dict:
    """Parse '2026-09-06J, 2026-09-13G, ...' into {date: [schools]}.

    Each token is an ISO date followed by a single host code (J/E/G, see
    HOST_CODE_SCHOOLS). Whitespace, newlines and a trailing comma are ignored.
    Raises ValueError with a user-facing message on bad input.
    """
    out = {}
    for token in raw.replace("\n", ",").split(","):
        token = token.strip()
        if not token:
            continue
        code = token[-1].upper()
        if code not in HOST_CODE_SCHOOLS:
            raise ValueError(
                f"`{token}` must end in **J** (joint), **E** (Emory service) or "
                "**G** (GT service)."
            )
        try:
            d = _date.fromisoformat(token[:-1].strip())
        except ValueError:
            raise ValueError(
                f"`{token}` — put a `YYYY-MM-DD` date before the letter."
            )
        if d in out:
            raise ValueError(f"`{d.isoformat()}` is listed more than once.")
        out[d] = list(HOST_CODE_SCHOOLS[code])
    return out


def schools_for_occurrence(ride_date, ride_type, sunday_hosts: dict):
    """Which schools an occurrence belongs to. Sundays present in `sunday_hosts`
    use that mapping; everything else (Fridays, unmapped Sundays) is all schools."""
    if ride_type == "S" and ride_date in sunday_hosts:
        return list(sunday_hosts[ride_date])
    return list(SCHOOLS)


# Select-menu option values: "YYYY-MM-DD|F"  <->  (date, "F")
def encode_occurrence(ride_date, ride_type: str) -> str:
    return f"{ride_date.isoformat()}|{ride_type}"


def decode_occurrence(value: str):
    iso, ride_type = value.split("|", 1)
    return _date.fromisoformat(iso), ride_type


def occurrence_label(ride_date, ride_type: str) -> str:
    return f"{fmt_ride_date(ride_date)} · {ride_type_label(ride_type)}"


def _month_title(month: str) -> str:
    """'2026-09' -> 'September 2026'."""
    try:
        return datetime.strptime(month, "%Y-%m").strftime("%B %Y")
    except ValueError:
        return month


def _trunc(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 1] + "…"


async def _channel(bot, channel_id):
    if not channel_id:
        return None
    ch = bot.get_channel(channel_id)
    if ch is None:
        try:
            ch = await bot.fetch_channel(channel_id)
        except Exception:
            ch = None
    return ch


async def _resolve_member(guild, user_id):
    if not guild:
        return None
    member = guild.get_member(user_id)
    if member is None:
        try:
            member = await guild.fetch_member(user_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            member = None
    return member


async def _display_names(bot, user_ids):
    guild = bot.get_guild(SERVER_ID)
    names = {}
    for user_id in set(user_ids):
        member = await _resolve_member(guild, user_id)
        names[user_id] = member.display_name if member else f"Unknown ({user_id})"
    return names


async def _send_admin_note(bot, lines):
    admin_ch = await _channel(bot, ADMIN_CHANNEL_ID)
    if admin_ch:
        try:
            await admin_ch.send("\n".join(lines))
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────
# DB — polls
# ─────────────────────────────────────────────────────────────
_POLL_COLUMNS = "id, month, state, admin_message_id"


async def create_poll(month: str) -> str:
    poll_id = str(uuid.uuid4())
    await execute(
        "INSERT INTO availability_polls (id, month) VALUES ($1, $2)",
        (poll_id, month),
    )
    return poll_id


async def get_poll_by_month(month: str, active_only: bool = False):
    query = f"SELECT {_POLL_COLUMNS} FROM availability_polls WHERE month=$1"
    if active_only:
        query += " AND state <> 'closed'"
    query += " ORDER BY created_at DESC"
    return await fetchone(query, (month,))


async def get_poll(poll_id):
    return await fetchone(
        f"SELECT {_POLL_COLUMNS} FROM availability_polls WHERE id=$1",
        (poll_id,),
    )


async def set_poll_state(poll_id, state: str):
    await execute(
        "UPDATE availability_polls SET state=$1 WHERE id=$2",
        (state, poll_id),
    )


async def add_poll_message(poll_id, school, channel_id, message_id):
    await execute(
        """
        INSERT INTO availability_poll_messages (poll_id, school, channel_id, message_id)
        VALUES ($1, $2, $3, $4)
        ON CONFLICT (poll_id, school)
        DO UPDATE SET channel_id = EXCLUDED.channel_id, message_id = EXCLUDED.message_id
        """,
        (poll_id, school, channel_id, message_id),
    )


async def get_poll_messages(poll_id):
    rows = await fetchall(
        "SELECT school, channel_id, message_id FROM availability_poll_messages WHERE poll_id=$1",
        (poll_id,),
    )
    return [(r["school"], r["channel_id"], r["message_id"]) for r in rows]


# ─────────────────────────────────────────────────────────────
# DB — occurrences
# ─────────────────────────────────────────────────────────────
async def add_occurrences(poll_id, occurrences):
    """occurrences: iterable of (ride_date, ride_type, schools_list)."""
    await executemany(
        "INSERT INTO availability_occurrences (poll_id, ride_date, ride_type, schools) "
        "VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING",
        [(poll_id, d, t, ",".join(sch)) for d, t, sch in occurrences],
    )


async def get_occurrences(poll_id, school=None):
    """All (ride_date, ride_type) for the poll, ordered. If `school` is given,
    only the occurrences that school's drivers are needed for."""
    rows = await fetchall(
        "SELECT ride_date, ride_type, schools FROM availability_occurrences "
        "WHERE poll_id=$1 ORDER BY ride_date, ride_type",
        (poll_id,),
    )
    return [
        (r["ride_date"], r["ride_type"])
        for r in rows
        if school is None or school in r["schools"].split(",")
    ]


# ─────────────────────────────────────────────────────────────
# DB — availability entries
# ─────────────────────────────────────────────────────────────
async def replace_entries(poll_id, user_id, school, picks):
    """picks: iterable of (ride_date, ride_type). Replaces ALL of this user's
    entries for the poll with the given set."""
    await execute(
        "DELETE FROM availability_entries WHERE poll_id=$1 AND user_id=$2",
        (poll_id, user_id),
    )
    await executemany(
        """
        INSERT INTO availability_entries (poll_id, user_id, ride_date, ride_type, school)
        VALUES ($1, $2, $3, $4, $5)
        """,
        [(poll_id, user_id, d, t, school) for d, t in picks],
    )


async def get_entries(poll_id, user_id=None):
    """(user_id, ride_date, ride_type, school) for the poll, optionally for one user."""
    query = "SELECT user_id, ride_date, ride_type, school FROM availability_entries WHERE poll_id=$1"
    params = (poll_id,)
    if user_id is not None:
        query += " AND user_id=$2"
        params += (user_id,)
    rows = await fetchall(query + " ORDER BY ride_date, ride_type", params)
    return [(r["user_id"], r["ride_date"], r["ride_type"], r["school"]) for r in rows]


# ─────────────────────────────────────────────────────────────
# DB — assignments
# ─────────────────────────────────────────────────────────────
async def write_assignments(poll_id, assignments, assigned_by="auto"):
    """assignments: iterable of (user_id, ride_date, ride_type, school)."""
    await executemany(
        """
        INSERT INTO availability_assignments (poll_id, user_id, ride_date, ride_type, school, assigned_by)
        VALUES ($1, $2, $3, $4, $5, $6)
        ON CONFLICT (poll_id, user_id, ride_date, ride_type)
        DO UPDATE SET school = EXCLUDED.school, assigned_by = EXCLUDED.assigned_by
        """,
        [(poll_id, uid, d, t, school, assigned_by) for uid, d, t, school in assignments],
    )


async def get_assignments(poll_id):
    rows = await fetchall(
        "SELECT user_id, ride_date, ride_type, school, assigned_by FROM availability_assignments WHERE poll_id=$1",
        (poll_id,),
    )
    return [
        (r["user_id"], r["ride_date"], r["ride_type"], r["school"], r["assigned_by"])
        for r in rows
    ]


async def get_assignments_for_ride(ride_date, ride_type):
    rows = await fetchall(
        "SELECT user_id, school FROM availability_assignments WHERE ride_date=$1 AND ride_type=$2",
        (ride_date, ride_type),
    )
    return [(r["user_id"], r["school"]) for r in rows]


# ─────────────────────────────────────────────────────────────
# DB — recurring days ("Every Friday" / "Every Sunday")
# ─────────────────────────────────────────────────────────────
async def get_recurring(user_id) -> set:
    rows = await fetchall("SELECT ride_type FROM driver_recurring WHERE user_id=$1", (user_id,))
    return {r["ride_type"] for r in rows}


async def set_recurring(user_id, ride_types):
    ride_types = {t for t in ride_types if t in ("F", "S")}
    await execute(
        "DELETE FROM driver_recurring WHERE user_id=$1 AND NOT (ride_type = ANY($2::text[]))",
        (user_id, sorted(ride_types)),
    )
    await executemany(
        "INSERT INTO driver_recurring (user_id, ride_type) VALUES ($1, $2) ON CONFLICT DO NOTHING",
        [(user_id, t) for t in sorted(ride_types)],
    )


# Seats assumed for a driver whose seat count isn't known
DEFAULT_SEATS = 4


async def release_driver_from_schedule(conn, user_id, ride_date, ride_type):
    """A user withdrew from a ride: take them off the schedule for it and clear
    that date from their availability.

    Without this their assignment stays behind and the next reconcile (another
    driver's top-up, Assign, announcement send) signs them back up.
    Clearing the availability keeps a full Assign re-run from re-picking them.

    Runs on the caller's connection so it commits together with the withdrawal
    itself. Returns the poll ids whose schedule changed (to refresh).
    """
    if not ride_date or ride_type not in ("F", "S"):
        return []
    released = await conn.fetch(
        """
        DELETE FROM availability_assignments
        WHERE user_id=$1 AND ride_date=$2 AND ride_type=$3
        RETURNING poll_id
        """,
        user_id, ride_date, ride_type,
    )
    await conn.execute(
        """
        DELETE FROM availability_entries
        WHERE user_id=$1 AND ride_date=$2 AND ride_type=$3
        """,
        user_id, ride_date, ride_type,
    )
    return sorted({r["poll_id"] for r in released}, key=str)


# ─────────────────────────────────────────────────────────────
# Announcement pipeline
# ─────────────────────────────────────────────────────────────
async def prefill_announcement_drivers(bot, announcement_id, ride_date, content_category):
    """Reconcile a reactable announcement's driver signups with the current
    availability assignments for its ride:

    - auto-register assigned drivers who aren't signed up yet, and
    - withdraw drivers that were auto-added but are no longer assigned.

    Manually-signed-up drivers (auto_assigned = FALSE) are never touched, and
    extra drivers can still sign up manually. A driver is auto-registered only if
    they have saved seats + phone (`saved_info`); anyone missing that is reported
    to the admin channel and must sign up manually.

    Safe to call repeatedly (idempotent). Runs both when an announcement is sent
    and whenever assignments change (Assign button, late-availability top-ups).
    """
    if not ride_date or content_category not in ("F", "S"):
        return

    assigned = dict(await get_assignments_for_ride(ride_date, content_category))  # user_id -> school

    existing = await fetchall(
        "SELECT user_id, auto_assigned FROM ride_entries WHERE announcement_id=$1 AND role='driver'",
        (announcement_id,),
    )
    existing_ids = {r["user_id"] for r in existing}
    auto_ids = {r["user_id"] for r in existing if r["auto_assigned"]}

    to_add = [(uid, school) for uid, school in assigned.items() if uid not in existing_ids]
    to_remove = [uid for uid in auto_ids if uid not in assigned]

    if not to_add and not to_remove:
        return

    guild = bot.get_guild(SERVER_ID)
    added, removed = 0, 0
    missing = []       # not in the server — can't register
    incomplete = []    # registered, but no saved seats/phone to fill in

    # ── Register newly assigned drivers ──
    for user_id, school in to_add:
        member = await _resolve_member(guild, user_id)
        if member is None:
            missing.append(user_id)
            continue

        saved = await fetchone(
            "SELECT seats, phone FROM saved_info WHERE user_id=$1", (user_id,)
        )
        has_saved = bool(saved and saved["seats"] is not None)
        # No saved data — register them anyway with blanks; they (or an admin)
        # fill in seats/phone later via the "I'm a Driver" button.
        seats, phone = (saved["seats"], saved["phone"]) if has_saved else (0, "")

        # ON CONFLICT: the user may already have a non-driver row (e.g. a rider
        # signup) or a concurrent reconcile may have inserted them — leave it be.
        async with row_lock:
            row = await fetchone(
                """
                INSERT INTO ride_entries (
                    announcement_id, user_id, school, role, seats, updated_at, phone, info, row_num, auto_assigned
                )
                SELECT $1, $2, $3, 'driver', $4, NOW(), $5, '',
                       COALESCE((
                           SELECT MAX(row_num) FROM ride_entries
                           WHERE announcement_id = $1 AND role = 'driver' AND school = $3
                       ), 0) + 1,
                       TRUE
                -- Re-check the assignment at insert time: the driver may have
                -- withdrawn (and been taken off the schedule) since it was read.
                WHERE EXISTS (
                    SELECT 1 FROM availability_assignments
                    WHERE user_id = $2 AND ride_date = $6 AND ride_type = $7
                )
                ON CONFLICT (announcement_id, user_id) DO NOTHING
                RETURNING row_num
                """,
                (announcement_id, user_id, school, seats, phone, ride_date, content_category),
            )
        if row is None:
            continue
        if not has_saved:
            incomplete.append(member)
        added += 1

    # ── Withdraw drivers that were auto-added but are no longer assigned ──
    for user_id in to_remove:
        entry = await fetchone(
            """
            DELETE FROM ride_entries
            WHERE announcement_id=$1 AND user_id=$2 AND role='driver' AND auto_assigned=TRUE
            RETURNING school, seats, phone, info, row_num
            """,
            (announcement_id, user_id),
        )
        if not entry:
            continue
        removed += 1

    if added or removed:
        # One background rebuild of the sheet tab from the DB, instead of a
        # request per driver (those ran back-to-back and stalled the scheduler).
        schedule_resync(bot, announcement_id)
        await refresh_dashboard_for_announcement(bot, announcement_id)

    if added or removed or missing or incomplete:
        lines = [
            f"🔗 **Driver pipeline** · {ride_type_label(content_category)} "
            f"{fmt_ride_date(ride_date)}"
        ]
        if added:
            lines.append(f"• Auto-registered **{added}** assigned driver(s).")
        if removed:
            lines.append(f"• Withdrew **{removed}** driver(s) no longer assigned.")
        if incomplete:
            who = ", ".join(m.display_name for m in incomplete)
            lines.append(
                f"• ⚠️ Registered with **no seats/phone on file** — have them "
                f'press "I\'m a Driver" to fill it in: {who}'
            )
        if missing:
            who = ", ".join(f"<@{uid}>" for uid in missing)
            lines.append(
                f"• ⚠️ Assigned but not in the server — skipped: {who}"
            )
        await _send_admin_note(bot, lines)


async def sync_assignments_to_announcements(bot, ride_date, ride_type) -> int:
    """Reconcile every already-sent reactable announcement whose ride matches this
    occurrence. Returns the number of announcements touched."""
    anns = await fetchall(
        """
        SELECT id FROM announcements
        WHERE state='sent' AND reactable=TRUE
          AND ride_date=$1 AND content_category=$2
        """,
        (ride_date, ride_type),
    )
    for r in anns:
        await prefill_announcement_drivers(bot, r["id"], ride_date, ride_type)
    return len(anns)


async def request_drivers_if_short(bot, announcement_id, ride_date, content_category) -> int:
    """Called when a ride's signup form closes: for each school with fewer driver
    seats than riders on this announcement, post an urgent call for drivers to
    that school's availability channel. Returns how many channels were posted to."""
    if not ride_date or content_category not in ("F", "S"):
        return 0

    rows = await fetchall(
        "SELECT school, role, seats FROM ride_entries WHERE announcement_id=$1",
        (announcement_id,),
    )
    seats = defaultdict(int)
    riders = defaultdict(int)
    for r in rows:
        if r["role"] == "driver":
            seats[r["school"]] += r["seats"] or 0
        elif r["role"] == "rider":
            riders[r["school"]] += 1

    posted = 0
    for school in SCHOOLS:
        short = riders[school] - seats[school]
        if short <= 0:
            continue
        ch = await _channel(bot, AVAILABILITY_CHANNELS.get(school))
        if ch is None:
            continue
        emoji, _ = SCHOOL_STYLE[school]
        try:
            await ch.send(
                f"🚨 **{emoji} {school} drivers needed — "
                f"{ride_type_label(content_category)} {fmt_ride_date(ride_date)}**\n"
                f"Signups just closed with **{seats[school]}** seat(s) for "
                f"**{riders[school]}** rider(s) — short **{short}**. "
                "If you can still drive, register ASAP."
            )
            posted += 1
        except Exception:
            pass
    return posted


_topup_locks: dict = defaultdict(asyncio.Lock)


async def poll_for_ride(ride_date, ride_type):
    """The availability poll that covers this ride, if any (closed ones too:
    closing only stops new availability, the schedule stays)."""
    return await fetchone(
        """
        SELECT p.id, p.state FROM availability_polls p
        JOIN availability_occurrences o ON o.poll_id = p.id
        WHERE o.ride_date = $1 AND o.ride_type = $2
        ORDER BY p.created_at DESC LIMIT 1
        """,
        (ride_date, ride_type),
    )


async def topup_for_riders(bot, announcement_id) -> list:
    """While a ride's signups are open: for each school with more riders than
    driver seats, assign more of the drivers who said they're available (fewest
    assignments this month first) until the seats cover the riders, register
    them on the announcement and DM them. Drivers with no seat count on file are
    assumed to bring DEFAULT_SEATS. Returns [(user_id, school)] added."""
    ann = await fetchone(
        "SELECT state, reactable, ride_date, content_category FROM announcements WHERE id=$1",
        (announcement_id,),
    )
    if not ann or ann["state"] != "sent" or not ann["reactable"]:
        return []
    ride_date, ride_type = ann["ride_date"], ann["content_category"]
    if not ride_date or ride_type not in ("F", "S"):
        return []

    async with _topup_locks[str(announcement_id)]:
        poll = await poll_for_ride(ride_date, ride_type)
        if not poll:
            return []
        poll_id = poll["id"]

        rows = await fetchall(
            "SELECT user_id, school, role, seats FROM ride_entries WHERE announcement_id=$1",
            (announcement_id,),
        )
        signed_up = {r["user_id"] for r in rows}
        riders, seats = defaultdict(int), defaultdict(int)
        for r in rows:
            if r["role"] == "rider":
                riders[r["school"]] += 1
            elif r["role"] == "driver":
                seats[r["school"]] += r["seats"] or DEFAULT_SEATS

        assigned_here = {uid for uid, _ in await get_assignments_for_ride(ride_date, ride_type)}
        load = defaultdict(int)
        for uid, *_ in await get_assignments(poll_id):
            load[uid] += 1

        added = []
        for school in SCHOOLS:
            short = riders[school] - seats[school]
            if short <= 0:
                continue
            candidates = sorted(
                (
                    uid for uid, d, t, sch in await get_entries(poll_id)
                    if (d, t) == (ride_date, ride_type) and sch == school
                    and uid not in assigned_here and uid not in signed_up
                ),
                key=lambda u: (load[u], u),
            )
            for uid in candidates:
                if short <= 0:
                    break
                saved = await fetchone("SELECT seats FROM saved_info WHERE user_id=$1", (uid,))
                short -= (saved["seats"] if saved and saved["seats"] else DEFAULT_SEATS)
                added.append((uid, school))
                assigned_here.add(uid)

        if not added:
            return []
        await write_assignments(
            poll_id, [(uid, ride_date, ride_type, school) for uid, school in added], assigned_by="auto-riders"
        )
        await prefill_announcement_drivers(bot, announcement_id, ride_date, ride_type)

    label = occurrence_label(ride_date, ride_type)
    names = await _display_names(bot, [uid for uid, _ in added])
    not_reached = []
    for uid, school in added:
        try:
            user = bot.get_user(uid) or await bot.fetch_user(uid)
            await user.send(
                f"🚗 More riders signed up for **{label}** than there are seats, so you've been "
                f"**added as a driver** (you said you were available). It's on the ride's "
                "signup post now. If you can't make it, press **Withdraw** on that post."
            )
        except Exception:
            not_reached.append(names.get(uid, str(uid)))
    lines = [f"🚗 **More drivers pulled in · {label}**",
             "Riders outgrew the seats, so these available drivers were added:"]
    lines += [f"• {names.get(uid, str(uid))} ({school})" for uid, school in added]
    if not_reached:
        lines.append(f"⚠️ Couldn't DM (DMs closed): {', '.join(not_reached)}. Let them know.")
    await _send_admin_note(bot, lines)
    await refresh_admin_message(bot, poll_id)
    return added


async def topup_open_rides(bot, user_id, picks) -> list:
    """A driver just marked (or was given) availability: re-check any ride on
    those dates whose signups are already open, in case it's short on seats.
    Returns the (ride_date, ride_type) this driver was added to."""
    got = []
    for ride_date, ride_type in sorted(set(picks)):
        anns = await fetchall(
            "SELECT id FROM announcements WHERE state='sent' AND reactable=TRUE "
            "AND ride_date=$1 AND content_category=$2",
            (ride_date, ride_type),
        )
        for a in anns:
            try:
                added = await topup_for_riders(bot, a["id"])
            except Exception as e:
                print(f"[availability] top-up after availability failed: {e}")
                continue
            if any(uid == user_id for uid, _ in added):
                got.append((ride_date, ride_type))
    return got


# ─────────────────────────────────────────────────────────────
# Rendering
# ─────────────────────────────────────────────────────────────
def _load_bars(load, names) -> str:
    """load: {user_id: count}. Returns a fenced code block of block-bar rows."""
    if not load:
        return "_nobody assigned yet_"
    rows = []
    for user_id, count in sorted(
        load.items(), key=lambda kv: (-kv[1], names.get(kv[0], "").casefold())
    ):
        label = _trunc(names.get(user_id, str(user_id)), 15).ljust(15)
        rows.append(f"{label} {'█' * count} {count}")
    return "```\n" + "\n".join(rows) + "\n```"


async def render_availability_embeds(bot, poll_id) -> list:
    """Per school: who's available for each ride, and each driver's dates."""
    poll = await get_poll(poll_id)
    if not poll:
        return []
    month = poll["month"]

    school_occ = {s: await get_occurrences(poll_id, s) for s in SCHOOLS}
    entries = await get_entries(poll_id)

    names = await _display_names(bot, [uid for uid, *_ in entries])

    # school -> user_id -> set of (date, type)
    picks = {s: defaultdict(set) for s in SCHOOLS}
    for user_id, ride_date, ride_type, school in entries:
        if school in picks:
            picks[school][user_id].add((ride_date, ride_type))

    embeds = []
    for school in SCHOOLS:
        emoji, color = SCHOOL_STYLE[school]
        by_user = picks[school]

        # By-ride list
        ride_lines = []
        for occ in school_occ[school]:
            drivers = sorted(
                (names.get(uid, str(uid)) for uid, p in by_user.items() if occ in p),
                key=str.casefold,
            )
            ride_lines.append(
                f"**{occurrence_label(*occ)}** · {len(drivers)} available — "
                + (", ".join(drivers) if drivers else "*nobody*")
            )

        # By-driver list
        driver_lines = []
        for uid, p in sorted(
            by_user.items(), key=lambda kv: names.get(kv[0], str(kv[0])).casefold()
        ):
            dates = ", ".join(fmt_ride_date(d) for d, _ in sorted(p))
            driver_lines.append(
                f"• **{names.get(uid, str(uid))}** ({len(p)}) — {dates}"
            )

        body = "**By ride**\n" + (
            "\n".join(ride_lines) if ride_lines else "*No ride dates.*"
        )
        body += "\n\n**By driver**\n" + (
            "\n".join(driver_lines) if driver_lines else "*No responses yet.*"
        )

        embeds.append(
            discord.Embed(
                title=f"{emoji} {school} — Availability · {_month_title(month)}",
                description=body,
                color=color,
            )
        )
    return embeds


async def render_schedule_embeds(bot, poll_id, assignments=None) -> list:
    """Summary embed plus one per-school schedule (coverage, load, unassigned)."""
    poll = await get_poll(poll_id)
    if not poll:
        return []
    month = poll["month"]

    school_occ = {s: await get_occurrences(poll_id, s) for s in SCHOOLS}
    entries = await get_entries(poll_id)
    if assignments is None:
        assignments = await get_assignments(poll_id)

    all_ids = [uid for uid, *_ in entries] + [uid for uid, *_ in assignments]
    names = await _display_names(bot, all_ids)

    # school -> occurrence -> [user_id]
    assigned = {s: defaultdict(list) for s in SCHOOLS}
    load = {s: defaultdict(int) for s in SCHOOLS}
    for user_id, ride_date, ride_type, school, _by in assignments:
        if school in assigned:
            assigned[school][(ride_date, ride_type)].append(user_id)
            load[school][user_id] += 1

    submitted = {s: set() for s in SCHOOLS}
    for user_id, ride_date, ride_type, school in entries:
        if school in submitted:
            submitted[school].add(user_id)

    summary = discord.Embed(
        title=f"🚗 Driving Schedule · {_month_title(month)}",
        description=(
            "Drivers are added to a ride automatically while its signups are open, "
            "whenever riders outnumber seats, picking from those available that day "
            "(fewest rides this month first). Admins can also place drivers by hand "
            "on the website."
        ),
        color=discord.Color.green(),
    )
    for school in SCHOOLS:
        emoji, _ = SCHOOL_STYLE[school]
        n = len(load[school])
        summary.add_field(
            name=f"{emoji} {school}",
            value=f"**{len(submitted[school])}** available · **{n}** driving so far",
            inline=True,
        )

    embeds = [summary]
    for school in SCHOOLS:
        emoji, color = SCHOOL_STYLE[school]

        if not school_occ[school]:
            rows = ["_No ride dates._"]
        else:
            rows = []
            for (ride_date, ride_type) in school_occ[school]:
                drivers = assigned[school].get((ride_date, ride_type), [])
                label = f"{fmt_ride_date(ride_date)}"
                who = (
                    ", ".join(sorted(names.get(u, str(u)) for u in drivers))
                    if drivers
                    else "—"
                )
                rows.append(f"{label:<12}{len(drivers):<4}{who}")
        schedule_block = "```\n" + "\n".join(rows) + "\n```"

        unassigned = sorted(
            (
                names.get(u, str(u))
                for u in submitted[school]
                if load[school].get(u, 0) == 0
            ),
            key=str.casefold,
        )

        desc = schedule_block + "\n**Driver load**\n" + _load_bars(load[school], names)
        if unassigned:
            desc += "\n**Available, not driving yet:** " + ", ".join(unassigned)

        embeds.append(
            discord.Embed(
                title=f"{emoji} {school} — Driving Schedule",
                description=desc,
                color=color,
            )
        )
    return embeds


# ─────────────────────────────────────────────────────────────
# Admin message — one live message per poll (availability, then the schedule)
# ─────────────────────────────────────────────────────────────
async def refresh_admin_message(bot, poll_id, repost=False):
    """Render the poll's admin-channel message: the driving schedule once the
    poll is assigned (or has any assignments), the availability list before
    that, with the admin control buttons (AdminPanelView) underneath. Edits the
    stored message in place, posting a new one if it's missing
    or deleted. repost=True deletes the old message and posts a fresh one at the
    bottom of the channel. Returns the message id (or None on failure)."""
    poll = await get_poll(poll_id)
    if not poll:
        return None

    assignments = await get_assignments(poll_id)
    if assignments:
        embeds = await render_schedule_embeds(bot, poll_id, assignments)
    else:
        embeds = await render_availability_embeds(bot, poll_id)

    admin_ch = await _channel(bot, ADMIN_CHANNEL_ID)
    if admin_ch is None or not embeds:
        return None
    view = AdminPanelView(poll_id, poll["state"])

    msg_id = poll["admin_message_id"]
    if msg_id:
        try:
            msg = await admin_ch.fetch_message(msg_id)
            if not repost:
                await msg.edit(content=None, embeds=embeds, view=view)
                return msg_id
            await msg.delete()
        except Exception:
            pass  # missing/deleted — fall through and post a new one

    msg = await admin_ch.send(embeds=embeds, view=view)
    await execute(
        "UPDATE availability_polls SET admin_message_id=$1 WHERE id=$2",
        (msg.id, poll_id),
    )
    return msg.id


# ─────────────────────────────────────────────────────────────
# Admin actions (behind the admin message's buttons)
# Each returns the ephemeral reply to show the admin.
# ─────────────────────────────────────────────────────────────
async def run_close(bot, poll) -> str:
    """Close the poll: disable every school's dropdown and the admin message's
    Assign / Close buttons."""
    poll = await get_poll(poll["id"])
    if not poll or poll["state"] == "closed":
        return "ℹ️ This availability poll is already closed."
    await set_poll_state(poll["id"], "closed")

    for school, channel_id, message_id in await get_poll_messages(poll["id"]):
        occurrences = await get_occurrences(poll["id"], school)
        closed_view = AvailabilityView(poll["id"], school, occurrences, is_closed=True)
        channel = await _channel(bot, channel_id)
        if not channel:
            continue
        try:
            msg = await channel.fetch_message(message_id)
            await msg.edit(
                content=availability_message_text(school, poll["month"], occurrences, closed=True),
                view=closed_view,
            )
        except Exception:
            pass

    await refresh_admin_message(bot, poll["id"])
    return f"✅ Closed the availability poll for `{poll['month']}`."


# ─────────────────────────────────────────────────────────────
# Availability View (persistent, driver-facing, one per school)
# ─────────────────────────────────────────────────────────────
RIDE_TYPE_SECTIONS = {"F": "Fridays · PM", "S": "Sundays · Service"}


def availability_message_text(school, month, occurrences, closed=False) -> str:
    if closed:
        return f"**🗓 {school} Driver Availability — {_month_title(month)}**\n🔒 This availability poll is closed."
    fridays = ", ".join(fmt_ride_date(d) for d, t in occurrences if t == "F") or "none"
    sundays = ", ".join(fmt_ride_date(d) for d, t in occurrences if t == "S") or "none"
    return (
        f"**🗓 {school} Driver Availability — {_month_title(month)}**\n"
        "Press **Set my availability** and tick every ride you can drive. "
        "You can come back and change it any time; saving again replaces your answer.\n\n"
        f"**Fridays (PM):** {fridays}\n**Sundays (Service):** {sundays}"
    )


class AvailabilityModal(discord.ui.Modal):
    """Checkbox form: one list per ride type (pre-ticked with the driver's
    current answer, or their recurring days if they haven't answered yet), and
    an "Every Friday / Every Sunday" list that carries into future months."""

    def __init__(self, view, occurrences, current: set, recurring: set):
        super().__init__(title=f"{view.school} availability", timeout=600)
        self.view_ref = view
        self.groups = {}
        answered = bool(current)
        for ride_type, heading in RIDE_TYPE_SECTIONS.items():
            dates = [(d, t) for d, t in occurrences if t == ride_type]
            if not dates:
                continue
            group = discord.ui.CheckboxGroup(
                required=False,
                min_values=0,
                max_values=len(dates),
                options=[
                    discord.CheckboxGroupOption(
                        label=fmt_ride_date(d),
                        value=encode_occurrence(d, t),
                        default=((d, t) in current) if answered else (t in recurring),
                    )
                    for d, t in dates
                ],
            )
            self.groups[ride_type] = group
            self.add_item(discord.ui.Label(text=heading, description="Tick every date you can drive.", component=group))

        self.repeat = discord.ui.CheckboxGroup(
            required=False,
            min_values=0,
            max_values=2,
            options=[
                discord.CheckboxGroupOption(label="Every Friday", value="F", default="F" in recurring),
                discord.CheckboxGroupOption(label="Every Sunday", value="S", default="S" in recurring),
            ],
        )
        self.add_item(discord.ui.Label(
            text="Repeat in future months",
            description="Pre-ticks these days in next month's form. You can still untick any week.",
            component=self.repeat,
        ))

    async def on_submit(self, interaction: discord.Interaction):
        view = self.view_ref
        if not await view._guard(interaction):
            return
        picks = sorted(
            decode_occurrence(v) for g in self.groups.values() for v in g.values
        )
        await replace_entries(view.poll_id, interaction.user.id, view.school, picks)
        await set_recurring(interaction.user.id, self.repeat.values)

        repeat = " and ".join({"F": "every Friday", "S": "every Sunday"}[t] for t in sorted(self.repeat.values))
        if picks:
            lines = "\n".join(f"• {occurrence_label(d, t)}" for d, t in picks)
            msg = f"✅ Saved. You're available for:\n{lines}"
        else:
            msg = "✅ Saved. You're not marked available for any rides this month."
        if repeat:
            msg += f"\n\n🔁 Next month's form will start with {repeat} ticked."
        await interaction.response.send_message(msg, ephemeral=True)
        await view.after_save(interaction, picks)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        print(f"[availability] form error: {error}")
        if not interaction.response.is_done():
            await interaction.response.send_message("❌ Something went wrong saving that. Try again.", ephemeral=True)


class AvailabilityView(discord.ui.View):
    """Driver-facing, one per school: Set my availability (checkbox form),
    My schedule, Clear."""

    def __init__(self, poll_id, school, occurrences, is_closed: bool):
        super().__init__(timeout=None)
        self.poll_id = str(poll_id)
        self.school = school
        self.occurrences = list(occurrences)[:MAX_OPTIONS]

        # These custom_ids are persisted in already-posted Discord messages:
        # never change their format.
        suffix = f"{self.poll_id}:{school}"

        form = discord.ui.Button(
            label="Closed" if is_closed else "Set my availability",
            emoji="🗓",
            style=discord.ButtonStyle.primary,
            custom_id=f"avail:form:{suffix}",
            disabled=is_closed or not self.occurrences,
        )
        form.callback = self._on_form
        self.add_item(form)

        if not is_closed:
            mine = discord.ui.Button(
                label="My schedule",
                emoji="📋",
                style=discord.ButtonStyle.secondary,
                custom_id=f"avail:mine:{suffix}",
            )
            mine.callback = self._on_mine
            self.add_item(mine)

            clear = discord.ui.Button(
                label="Clear my availability",
                emoji="🗑",
                style=discord.ButtonStyle.danger,
                custom_id=f"avail:clear:{suffix}",
            )
            clear.callback = self._on_clear
            self.add_item(clear)

    # ──────────────── Helpers ────────────────
    async def _guard(self, interaction: discord.Interaction) -> bool:
        """Returns True if the interaction may proceed. Otherwise a response has
        already been sent."""
        poll = await get_poll(self.poll_id)
        if not poll or poll["state"] == "closed":
            await interaction.response.send_message(
                "❌ This availability poll is closed.", ephemeral=True
            )
            return False

        school = get_school(interaction.user)
        if not school:
            await interaction.response.send_message(
                "❌ You need a school role to submit availability.", ephemeral=True
            )
            return False
        if school != self.school:
            await interaction.response.send_message(
                f"❌ This form is for **{self.school}** drivers — you're in **{school}**. "
                "Use your own school's availability channel.",
                ephemeral=True,
            )
            return False
        return True

    async def after_save(self, interaction: discord.Interaction, picks):
        # A ride on one of these dates may already be open and short on seats
        added = await topup_open_rides(interaction.client, interaction.user.id, picks) if picks else []
        if added:
            got = "\n".join(f"• {occurrence_label(d, t)}" for d, t in added)
            await interaction.followup.send(
                "🚗 Signups for these rides are already open and short on seats, so you've been "
                f"**added as a driver**:\n{got}\n\nIf you can't make one, press **Withdraw** on its post.",
                ephemeral=True,
            )
        await refresh_admin_message(interaction.client, self.poll_id)

    # ──────────────── Callbacks ────────────────
    async def _on_form(self, interaction: discord.Interaction):
        if not await self._guard(interaction):
            return
        current = {(d, t) for _, d, t, _ in await get_entries(self.poll_id, interaction.user.id)}
        recurring = await get_recurring(interaction.user.id)
        occurrences = await get_occurrences(self.poll_id, self.school)
        await interaction.response.send_modal(AvailabilityModal(self, occurrences, current, recurring))

    async def _on_mine(self, interaction: discord.Interaction):
        uid = interaction.user.id
        entries = await get_entries(self.poll_id, uid)
        assigned = sorted(
            (d, t) for u, d, t, _s, _by in await get_assignments(self.poll_id) if u == uid
        )
        recurring = await get_recurring(uid)
        parts = []
        if assigned:
            parts.append("🚗 **You're driving:**\n" + "\n".join(f"• {occurrence_label(d, t)}" for d, t in assigned))
        if entries:
            parts.append("🗓 **You said you're available:**\n" + "\n".join(
                f"• {occurrence_label(d, t)}" for _, d, t, _ in entries
            ))
        else:
            parts.append("🗓 You haven't marked any availability for this month yet.")
        if recurring:
            parts.append("🔁 Repeating: " + " and ".join(
                {"F": "every Friday", "S": "every Sunday"}[t] for t in sorted(recurring)
            ))
        await interaction.response.send_message("\n\n".join(parts), ephemeral=True)

    async def _on_clear(self, interaction: discord.Interaction):
        if not await self._guard(interaction):
            return
        await replace_entries(self.poll_id, interaction.user.id, self.school, [])
        await interaction.response.send_message(
            "🗑 Cleared your availability for this month. (Rides you're already assigned to stay; "
            "press Withdraw on a ride's post to drop one.)",
            ephemeral=True,
        )
        await refresh_admin_message(interaction.client, self.poll_id)


def _is_admin(interaction: discord.Interaction) -> bool:
    perms = getattr(interaction.user, "guild_permissions", None)
    return bool(perms and perms.manage_messages)


# ─────────────────────────────────────────────────────────────
# Admin control panel (persistent, under the admin message)
# ─────────────────────────────────────────────────────────────
class AdminPanelView(discord.ui.View):
    """Availability / Close buttons. Buttons don't inherit a
    slash command's default_permissions, so every press checks manage_messages."""

    def __init__(self, poll_id, state: str):
        super().__init__(timeout=None)
        self.poll_id = str(poll_id)
        closed = state == "closed"
        self._button("Availability", "📋", discord.ButtonStyle.secondary, "availability", self._on_availability)
        self._button("Close poll", "🔒", discord.ButtonStyle.danger, "close", self._on_close, disabled=closed)

    def _button(self, label, emoji, style, action, callback, disabled=False):
        button = discord.ui.Button(
            label=label,
            emoji=emoji,
            style=style,
            custom_id=f"avail:admin:{action}:{self.poll_id}",
            disabled=disabled,
        )
        button.callback = callback
        self.add_item(button)

    async def _poll(self, interaction: discord.Interaction):
        """The poll, or None once an error reply has been sent."""
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "❌ Only admins can use these controls.", ephemeral=True
            )
            return None
        poll = await get_poll(self.poll_id)
        if not poll:
            await interaction.response.send_message(
                "❌ This availability poll no longer exists.", ephemeral=True
            )
        return poll

    async def _on_availability(self, interaction: discord.Interaction):
        poll = await self._poll(interaction)
        if not poll:
            return
        embeds = await render_availability_embeds(interaction.client, poll["id"])
        await interaction.response.send_message(embeds=embeds, ephemeral=True)

    async def _on_close(self, interaction: discord.Interaction):
        poll = await self._poll(interaction)
        if not poll:
            return
        if poll["state"] == "closed":
            await interaction.response.send_message(
                f"ℹ️ The `{poll['month']}` poll is already closed.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"🔒 Close the `{poll['month']}` poll? Drivers will no longer be able to submit "
            "availability. The schedule stays as assigned.",
            view=ConfirmView("Close poll", lambda: run_close(interaction.client, poll)),
            ephemeral=True,
        )


class ConfirmView(discord.ui.View):
    """Ephemeral confirm / cancel. `action` is a no-arg coroutine function that
    returns the reply text."""

    def __init__(self, label, action):
        super().__init__(timeout=120)
        self.action = action
        confirm = discord.ui.Button(label=label, style=discord.ButtonStyle.danger)
        confirm.callback = self._on_confirm
        self.add_item(confirm)
        cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)
        cancel.callback = self._on_cancel
        self.add_item(cancel)

    async def _on_confirm(self, interaction: discord.Interaction):
        self.stop()
        await interaction.response.edit_message(content="⏳ Working…", view=None)
        await interaction.edit_original_response(content=await self.action())

    async def _on_cancel(self, interaction: discord.Interaction):
        self.stop()
        await interaction.response.edit_message(content="Cancelled.", view=None)


async def restore_views(bot):
    """Re-register persistent views on startup: the dropdown of every poll that
    isn't closed (a closed poll's dropdown is disabled, so it needs no handler),
    and every poll's admin control panel (Availability still works once closed)."""
    rows = await fetchall(
        """
        SELECT m.poll_id, m.school
        FROM availability_poll_messages m
        JOIN availability_polls p ON p.id = m.poll_id
        WHERE p.state <> 'closed'
        """
    )
    for r in rows:
        occurrences = await get_occurrences(r["poll_id"], r["school"])
        bot.add_view(AvailabilityView(r["poll_id"], r["school"], occurrences, is_closed=False))

    # Messages posted before the checkbox form still carry the old dropdown:
    # swap them to the new buttons in place (once; later starts find nothing).
    from signups import spawn  # circular at import time
    spawn(_upgrade_old_poll_messages(bot))


def _has_old_dropdown(message) -> bool:
    for row in message.components:
        for child in getattr(row, "children", []):
            if (getattr(child, "custom_id", "") or "").startswith("avail:pick:"):
                return True
    return False


async def _upgrade_old_poll_messages(bot):
    await bot.wait_until_ready()
    rows = await fetchall(
        """
        SELECT m.poll_id, m.school, m.channel_id, m.message_id, p.month, p.state
        FROM availability_poll_messages m
        JOIN availability_polls p ON p.id = m.poll_id
        """
    )
    for r in rows:
        try:
            channel = await _channel(bot, r["channel_id"])
            if channel is None:
                continue
            msg = await channel.fetch_message(r["message_id"])
            if not _has_old_dropdown(msg):
                continue
            occurrences = await get_occurrences(r["poll_id"], r["school"])
            closed = r["state"] == "closed"
            await msg.edit(
                content=availability_message_text(r["school"], r["month"], occurrences, closed),
                view=AvailabilityView(r["poll_id"], r["school"], occurrences, is_closed=closed),
            )
            print(f"[availability] upgraded {r['school']} {r['month']} poll message to the checkbox form")
        except Exception as e:
            print(f"[availability] couldn't upgrade poll message {r['message_id']}: {e}")

    # Admin messages posted before Assign was removed still show its button:
    # re-render them in place.
    for r in await fetchall(
        "SELECT id FROM availability_polls WHERE admin_message_id IS NOT NULL AND state <> 'closed'"
    ):
        try:
            await refresh_admin_message(bot, r["id"])
        except Exception as e:
            print(f"[availability] couldn't refresh admin message for {r['id']}: {e}")

    for r in await fetchall(
        "SELECT id, state FROM availability_polls WHERE admin_message_id IS NOT NULL"
    ):
        bot.add_view(AdminPanelView(r["id"], r["state"]))


class AvailabilityError(Exception):
    """A user-facing reason an availability action can't be done."""

    def __init__(self, message, code="invalid", status=400):
        super().__init__(message)
        self.message, self.code, self.status = message, code, status


async def open_month(bot, month: str, exclude: str = "", sunday_host: str = "") -> dict:
    """Open a month's availability poll: validate, store the rides and post the
    form in each school's channel. Used by /availability_create and the website.
    Raises AvailabilityError with a message for the person asking."""
    try:
        parse_month(month)
    except ValueError:
        raise AvailabilityError(
            "❌ Invalid `month`. Use exactly `YYYY-MM` (e.g. 2026-09).")

    existing = await get_poll_by_month(month)
    if existing:
        raise AvailabilityError(
            f"❌ An availability check has already been run for `{month}` (state: {existing['state']}). "
            "A month can only be sent once. Manage it from the admin channel message or the website.",
        )

    excluded = set()
    for token in (t.strip() for t in exclude.split(",")):
        if not token:
            continue
        try:
            excluded.add(_date.fromisoformat(token))
        except ValueError:
            raise AvailabilityError(  # noqa: B904
                f"❌ Invalid date in `exclude`: `{token}`. Use `YYYY-MM-DD`.")

    occurrences = [o for o in month_ride_dates(month) if o[0] not in excluded]
    if not occurrences:
        raise AvailabilityError(
            "❌ No ride dates left after exclusions.")

    # Per-Sunday host campus -> which schools' drivers are needed.
    sunday_hosts = {}
    if sunday_host.strip():
        try:
            sunday_hosts = parse_sunday_hosts(sunday_host)
        except ValueError as e:
            raise AvailabilityError(f"❌ `sunday_host`: {e}") from None
        month_sundays = {d for d, t in occurrences if t == "S"}
        missing = month_sundays - set(sunday_hosts)
        extra = set(sunday_hosts) - month_sundays
        if missing or extra:
            parts = []
            if missing:
                parts.append(
                    "not listed: " + ", ".join(d.isoformat() for d in sorted(missing))
                )
            if extra:
                parts.append(
                    "not a Sunday this month (or excluded): "
                    + ", ".join(d.isoformat() for d in sorted(extra))
                )
            raise AvailabilityError(
                "❌ `sunday_host` must list every Sunday service this month, "
                "exactly once — " + "; ".join(parts),
            )

    # (date, ride_type, [schools]) — Fridays and unmapped Sundays go to all schools
    occ_rows = [
        (d, t, schools_for_occurrence(d, t, sunday_hosts))
        for d, t in occurrences
    ]


    channels = {}
    for school in SCHOOLS:
        ch = await _channel(bot, AVAILABILITY_CHANNELS.get(school))
        if ch is not None:
            channels[school] = ch
    if not channels:
        raise AvailabilityError(
            "❌ No availability channels configured. Set `AVAILABILITY_CHANNEL_ID_GT` "
            "and `AVAILABILITY_CHANNEL_ID_EMORY`."
        )

    poll_id = await create_poll(month)
    await add_occurrences(poll_id, occ_rows)

    posted = []
    for school, channel in channels.items():
        school_occ = [(d, t) for d, t, sch in occ_rows if school in sch]
        view = AvailabilityView(poll_id, school, school_occ, is_closed=False)
        bot.add_view(view)
        msg = await channel.send(
            content=availability_message_text(school, month, school_occ), view=view
        )
        await add_poll_message(poll_id, school, channel.id, msg.id)
        posted.append((school, channel))

    await refresh_admin_message(bot, poll_id)
    return {
        "poll_id": poll_id,
        "posted": posted,
        "missing": [s for s in SCHOOLS if s not in channels],
        "sunday_hosts": sunday_hosts,
    }


# ─────────────────────────────────────────────────────────────
# Admin website actions (bot_api.py)
# ─────────────────────────────────────────────────────────────
async def _poll_or_404(poll_id, allow_closed=True):
    poll = await get_poll(poll_id)
    if not poll:
        raise AvailabilityError("That availability month doesn't exist.", "not_found", 404)
    if not allow_closed and poll["state"] == "closed":
        raise AvailabilityError(f"The {poll['month']} poll is closed.", "closed", 409)
    return poll


def _ride(ride_date, ride_type):
    try:
        d = ride_date if isinstance(ride_date, _date) else _date.fromisoformat(str(ride_date))
    except ValueError:
        raise AvailabilityError("ride_date must be YYYY-MM-DD.") from None
    if ride_type not in ("F", "S"):
        raise AvailabilityError("ride_type must be F or S.")
    return d, ride_type


def _school(school):
    if school not in SCHOOLS:
        raise AvailabilityError(f"school must be one of {', '.join(SCHOOLS)}.")
    return school


async def admin_open_month(bot, month, exclude="", sunday_host=""):
    try:
        res = await open_month(bot, month, exclude, sunday_host)
    except AvailabilityError as e:
        e.message = e.message.removeprefix("❌ ")
        raise
    return {"poll_id": res["poll_id"], "missing_channels": res["missing"]}


async def admin_close(bot, poll_id):
    poll = await _poll_or_404(poll_id, allow_closed=False)
    return {"message": await run_close(bot, poll)}


async def admin_set_entries(bot, poll_id, user_id, school, picks):
    """Replace a driver's availability for the month on their behalf."""
    await _poll_or_404(poll_id, allow_closed=False)
    school = _school(school)
    allowed = set(await get_occurrences(poll_id, school))
    chosen = set()
    for p in picks:
        occ = _ride(p.get("ride_date"), p.get("ride_type"))
        if occ not in allowed:
            raise AvailabilityError(
                f"{occurrence_label(*occ)} isn't a {school} ride this month."
            )
        chosen.add(occ)
    await replace_entries(poll_id, user_id, school, sorted(chosen))
    added = await topup_open_rides(bot, user_id, chosen) if chosen else []
    await refresh_admin_message(bot, poll_id)
    return {"auto_assigned": [encode_occurrence(d, t) for d, t in added]}


async def admin_assign(bot, poll_id, user_id, ride_date, ride_type, school, by):
    await _poll_or_404(poll_id)
    occ = _ride(ride_date, ride_type)
    school = _school(school)
    if occ not in set(await get_occurrences(poll_id, school)):
        raise AvailabilityError(f"{occurrence_label(*occ)} isn't a {school} ride this month.")
    await write_assignments(poll_id, [(user_id, *occ, school)], assigned_by=f"web:{by}")
    synced = await sync_assignments_to_announcements(bot, *occ)
    await refresh_admin_message(bot, poll_id)
    return {"synced": synced}


async def admin_unassign(bot, poll_id, user_id, ride_date, ride_type):
    await _poll_or_404(poll_id)
    occ = _ride(ride_date, ride_type)
    row = await fetchone(
        "DELETE FROM availability_assignments "
        "WHERE poll_id=$1 AND user_id=$2 AND ride_date=$3 AND ride_type=$4 RETURNING 1",
        (poll_id, user_id, *occ),
    )
    if not row:
        raise AvailabilityError("That driver isn't assigned to this ride.", "not_found", 404)
    synced = await sync_assignments_to_announcements(bot, *occ)
    await refresh_admin_message(bot, poll_id)
    return {"synced": synced}


# ═════════════════════════════════════════════════════════════
# Slash command — everything after creation is done from the
# admin message's buttons
# ═════════════════════════════════════════════════════════════
class AvailabilityCommands(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    # ─────────────────────────────────────────────────────────────
    # Opens a monthly availability poll and posts a driver-facing
    # checkbox form into each school's availability channel.
    # ─────────────────────────────────────────────────────────────
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.command(
        name="availability_create",
        description="Open a monthly driver-availability poll (a checkbox form in each school's channel). Once per month.",
    )
    @app_commands.describe(
        month="Month to collect for. 'YYYY-MM', e.g. 2026-09. Every Friday + Sunday that month becomes an option.",
        exclude="Optional dates to skip (holidays). Comma-separated 'YYYY-MM-DD', e.g. 2026-09-25,2026-09-27",
        sunday_host="Optional per-Sunday host: e.g. 2026-09-06J, 2026-09-13G. J=joint, E=Emory service, G=GT service.",
    )
    async def availability_create(
        self,
        interaction: discord.Interaction,
        month: str,
        exclude: str = "",
        sunday_host: str = "",
    ):
        await interaction.response.defer(ephemeral=True)
        try:
            res = await open_month(self.bot, month, exclude, sunday_host)
        except AvailabilityError as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return

        sunday_hosts = res["sunday_hosts"]
        note = f"\n⚠️ No channel for: {', '.join(res['missing'])}" if res["missing"] else ""
        host_note = ""
        if sunday_hosts:
            rows = []
            for d in sorted(sunday_hosts):
                sch = sunday_hosts[d]
                who = ", ".join(sch) + ("" if len(sch) > 1 else " only")
                rows.append(f"• {occurrence_label(d, 'S')} → **{who}**")
            host_note = "\n\n**Sunday services — drivers needed from:**\n" + "\n".join(rows)

        await interaction.followup.send(
            f"✅ Availability poll created for `{month}` (`{res['poll_id']}`).\n"
            + "\n".join(f"{school} → {ch.mention}" for school, ch in res["posted"])
            + "\nA live availability display was posted to the admin channel — use its "
            "buttons (or the website) to assign, view availability and close the poll."
            + host_note
            + note,
            ephemeral=True,
        )
