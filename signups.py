"""Signup actions shared by the Discord buttons (views.py) and the admin
website's API (bot_api.py), so both behave exactly the same.

Functions here do the database write, the Google Sheet sync and the
availability-schedule release. They don't reply to anyone and don't refresh
the admin dashboard: callers do that once they've answered the user.
"""

import asyncio
import os
from collections import namedtuple

import asyncpg

from db import fetchone, execute, row_lock, transaction
from exporter import (
    mark_withdrawn_in_sheets, remove_from_sheets, schedule_resync,
    sheet_reply_ok, sync_to_sheets,
)
from time_utils import asks_after_service, is_ride_day, ride_type_label, syncs_to_sheets

INFO_MAX_LENGTH = 130
SCHOOLS = ("GT", "Emory", "GSU")
AFTER_SERVICE_VALUES = ("F", "R", "N")

# Stand-in for a discord.Member where only a name is needed (sheet rows),
# e.g. removing someone who has since left the server.
Named = namedtuple("Named", "id display_name")


class SignupError(Exception):
    """A signup action that can't go ahead. `message` is shown to the user."""

    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# ─────────────────────────────────────────────────────────────
# Validation (same rules the Discord modals have always used)
# ─────────────────────────────────────────────────────────────
def parse_seats(value, optional=False) -> int:
    """optional (admin entries): blank means not known yet, stored as 0 like
    an auto-assigned driver with nothing on file."""
    text = str(value).strip() if value is not None else ""
    if optional and not text:
        return 0
    if not text.isdigit() or int(text) <= 0:
        raise SignupError("seats", "Please enter a valid positive number of seats.")
    return int(text)


def parse_phone(value, optional=False) -> str:
    text = str(value).strip() if value is not None else ""
    if optional and not text:
        return ""
    if not text.isdigit() or len(text) != 10:
        raise SignupError("phone", "Please enter a valid phone number (e.g 9999999999 without dashes).")
    return text


def parse_info(value) -> str:
    text = value or ""
    if len(text) > INFO_MAX_LENGTH:
        raise SignupError("info", f"Additional information is limited to {INFO_MAX_LENGTH} characters.")
    return text


def parse_school(value) -> str:
    if value not in SCHOOLS:
        raise SignupError("school", f"School must be one of: {', '.join(SCHOOLS)}.")
    return value


def parse_after_service(value, content_category):
    if not asks_after_service(content_category):
        return None
    if value not in AFTER_SERVICE_VALUES:
        raise SignupError("after_service", "Choose F (food), R (return to campus) or N (no preference).")
    return value


# ─────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────
# Background tasks need a strong reference or they can be garbage-collected mid-run
_background_tasks = set()


def spawn(coro):
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _topup_drivers(bot, announcement_id):
    """Riders outgrew the seats? Pull in more available drivers (availability)."""
    from availability import topup_for_riders  # circular otherwise, see below
    try:
        await topup_for_riders(bot, announcement_id)
    except Exception as e:
        print(f"[signups] driver top-up failed for {announcement_id}: {e}")


async def _refresh_schedules(bot, poll_ids):
    # Imported here: availability imports views, so a top-level import would be circular
    from availability import refresh_admin_message
    for poll_id in poll_ids:
        try:
            await refresh_admin_message(bot, poll_id)
        except Exception as e:
            print(f"[withdraw] admin schedule refresh failed for {poll_id}: {e}")


async def announcement_category(announcement_id):
    row = await fetchone(
        "SELECT content_category FROM announcements WHERE id=$1 AND reactable=$2",
        (announcement_id, True),
    )
    return row[0] if row else "F"


async def _require_reactable(announcement_id):
    row = await fetchone(
        "SELECT content_category, ride_date FROM announcements WHERE id=$1 AND reactable=TRUE",
        (announcement_id,),
    )
    if not row:
        raise SignupError("not_found", "Announcement not found or doesn't take signups.", 404)
    return row


def sheet_confirmed(bot, announcement_id, receipt) -> bool:
    """The DB is the source of truth. If the sheet didn't confirm (no reply,
    error, or tracking another announcement), rebuild it from the DB in the
    background instead of failing the action."""
    if sheet_reply_ok(receipt):
        return True
    print(f"[sheets] unconfirmed sync for {announcement_id}: {receipt!r} — scheduling resync")
    schedule_resync(bot, announcement_id)
    return False


async def get_entry(announcement_id, user_id):
    return await fetchone(
        """
        SELECT user_id, school, role, seats, phone, info, row_num, auto_assigned, after_service
        FROM ride_entries
        WHERE announcement_id=$1 AND user_id=$2
        """,
        (announcement_id, user_id),
    )


# ─────────────────────────────────────────────────────────────
# Register
# ─────────────────────────────────────────────────────────────
async def register_driver(bot, announcement_id, member, school, seats, phone, info,
                          after_service=None, save_info=True) -> dict:
    """Sign `member` up as a driver, or update their details if they're already
    a driver (e.g. auto-registered from the availability schedule: their
    row_num is kept). Riders must withdraw first."""
    content_category = await announcement_category(announcement_id)

    existing = await get_entry(announcement_id, member.id)
    if existing and existing["role"] != "driver":
        raise SignupError("is_rider", "Already registered as a rider. Withdraw first to switch to driver.", 409)

    async with row_lock:
        row = await fetchone(
            """
            INSERT INTO ride_entries (
                announcement_id, user_id, school, role, seats, updated_at, phone, info, row_num, auto_assigned,
                after_service
            )
            SELECT
                $1, $2, $3, 'driver', $4, NOW(), $5, $6,
                COALESCE(MAX(row_num), 0) + 1, FALSE, $7
            FROM ride_entries
            WHERE announcement_id = $1
              AND role = 'driver'
              AND school = $3
            ON CONFLICT (announcement_id, user_id) DO UPDATE SET
                school = EXCLUDED.school,
                role = 'driver',
                seats = EXCLUDED.seats,
                phone = EXCLUDED.phone,
                info = EXCLUDED.info,
                after_service = EXCLUDED.after_service,
                updated_at = NOW(),
                auto_assigned = FALSE
            RETURNING row_num
            """,
            (announcement_id, member.id, school, seats, phone, info, after_service),
        )
    row_num = row["row_num"]

    synced = True
    if syncs_to_sheets(content_category):
        receipt = await sync_to_sheets(
            member=member, announcement_id=announcement_id, school=school, role="driver",
            seats=seats, phone=phone, info=info, count=row_num,
            content_category=content_category, after_service=after_service,
        )
        synced = sheet_confirmed(bot, announcement_id, receipt)

    if save_info:
        await execute(
            """
            INSERT INTO saved_info (user_id, role, seats, phone)
            VALUES ($1, 'driver', $2, $3)
            ON CONFLICT (user_id)
            DO UPDATE SET
                role = 'driver',
                seats = EXCLUDED.seats,
                phone = EXCLUDED.phone
            """,
            (member.id, seats, phone),
        )

    return {"row_num": row_num, "sheet_synced": synced}


async def register_rider(bot, announcement_id, member, school, phone, info,
                         after_service=None, save_info=True) -> dict:
    content_category = await announcement_category(announcement_id)

    try:
        async with row_lock:
            row = await fetchone(
                """
                INSERT INTO ride_entries (
                    announcement_id, user_id, school, role, seats, updated_at, phone, info, row_num,
                    after_service
                )
                SELECT
                    $1, $2, $3, 'rider', NULL, NOW(), $4, $5,
                    COALESCE(MAX(row_num), 0) + 1, $6
                FROM ride_entries
                WHERE announcement_id = $1
                  AND role = 'rider'
                  AND school = $3
                RETURNING row_num;
                """,
                (announcement_id, member.id, school, phone, info, after_service),
            )
    except asyncpg.UniqueViolationError:
        raise SignupError("already_registered", "Already registered for this announcement.", 409)
    row_num = row["row_num"]

    synced = True
    if syncs_to_sheets(content_category):
        receipt = await sync_to_sheets(
            member=member, announcement_id=announcement_id, school=school, role="rider",
            seats=None, phone=phone, info=info, count=row_num,
            content_category=content_category, after_service=after_service,
        )
        synced = sheet_confirmed(bot, announcement_id, receipt)

    if save_info:
        await execute(
            """
            INSERT INTO saved_info (user_id, role, seats, phone)
            VALUES ($1, 'rider', NULL, $2)
            ON CONFLICT (user_id)
            DO UPDATE SET
                role = 'rider',
                seats = COALESCE(EXCLUDED.seats, saved_info.seats),
                phone = COALESCE(EXCLUDED.phone, saved_info.phone)
            """,
            (member.id, phone),
        )

    spawn(_topup_drivers(bot, announcement_id))
    return {"row_num": row_num, "sheet_synced": synced}


# ─────────────────────────────────────────────────────────────
# Admin edit (website only): change details in place
# ─────────────────────────────────────────────────────────────
EDITABLE_FIELDS = ("school", "seats", "phone", "info", "after_service")


async def update_entry(bot, announcement_id, member, changes: dict) -> dict:
    """Edit someone's signup without moving them, unless their school changes
    (then they get the next row in the new school's block). `changes` holds only
    the fields being changed. auto_assigned is left alone: editing details
    isn't the same as taking them off the schedule."""
    ann = await _require_reactable(announcement_id)
    content_category = ann["content_category"]

    old = await get_entry(announcement_id, member.id)
    if not old:
        raise SignupError("not_registered", "That person isn't signed up for this announcement.", 404)

    unknown = set(changes) - set(EDITABLE_FIELDS)
    if unknown:
        raise SignupError("bad_field", f"Can't edit: {', '.join(sorted(unknown))}.")

    new = dict(old)
    if "school" in changes:
        new["school"] = parse_school(changes["school"])
    if "seats" in changes:
        if old["role"] != "driver":
            raise SignupError("seats", "Only drivers have seats.")
        new["seats"] = parse_seats(changes["seats"], optional=True)
    if "phone" in changes:
        new["phone"] = parse_phone(changes["phone"], optional=True)
    if "info" in changes:
        new["info"] = parse_info(changes["info"])
    if "after_service" in changes:
        new["after_service"] = parse_after_service(changes["after_service"], content_category)

    school_changed = new["school"] != old["school"]
    async with row_lock:
        if school_changed:
            row = await fetchone(
                """
                SELECT COALESCE(MAX(row_num), 0) + 1 AS next_row FROM ride_entries
                WHERE announcement_id=$1 AND role=$2 AND school=$3
                """,
                (announcement_id, old["role"], new["school"]),
            )
            new["row_num"] = row["next_row"]
        await execute(
            """
            UPDATE ride_entries
            SET school=$3, seats=$4, phone=$5, info=$6, after_service=$7, row_num=$8, updated_at=NOW()
            WHERE announcement_id=$1 AND user_id=$2
            """,
            (announcement_id, member.id, new["school"], new["seats"], new["phone"],
             new["info"], new["after_service"], new["row_num"]),
        )

    synced = True
    if syncs_to_sheets(content_category):
        if school_changed:
            receipt = await remove_from_sheets(
                member, announcement_id, old["school"], old["role"], old["seats"], old["phone"],
                old["info"], old["row_num"], content_category, old["after_service"],
            )
            synced = sheet_confirmed(bot, announcement_id, receipt)
        receipt = await sync_to_sheets(
            member=member, announcement_id=announcement_id, school=new["school"], role=new["role"],
            seats=new["seats"], phone=new["phone"], info=new["info"], count=new["row_num"],
            content_category=content_category, after_service=new["after_service"],
        )
        synced = sheet_confirmed(bot, announcement_id, receipt) and synced

    if {"seats", "school"} & changes.keys():
        spawn(_topup_drivers(bot, announcement_id))
    return {"entry": new, "sheet_synced": synced}


# ─────────────────────────────────────────────────────────────
# Withdraw (the Withdraw button, and removal from the website)
# ─────────────────────────────────────────────────────────────
async def withdraw(bot, announcement_id, user_id, member) -> dict | None:
    """Remove a signup. Returns None if they weren't signed up.

    Also takes them off the availability schedule for this ride, in the same
    transaction, so no later reconcile signs them back up. Done for riders too:
    someone scheduled to drive may have signed up as a rider, and leaving the
    assignment would re-add them as a driver.

    On the day of the ride a rider's sheet row is kept and their note set to
    "WITHDRAWN" instead of clearing it (coordinators are already working off the
    printed sheet by then).
    """
    cat_record = await fetchone(
        "SELECT content_category, ride_date FROM announcements WHERE id=$1",
        (announcement_id,),
    )
    content_category = cat_record[0] if cat_record else "F"
    ride_date = cat_record[1] if cat_record else None

    from availability import release_driver_from_schedule  # circular import

    released_polls = []
    async with transaction() as conn:
        entry = await conn.fetchrow(
            """
            DELETE FROM ride_entries
            WHERE user_id=$1 AND announcement_id=$2
            RETURNING school, role, seats, phone, info, row_num, after_service
            """,
            user_id, announcement_id,
        )
        if entry:
            released_polls = await release_driver_from_schedule(
                conn, user_id, ride_date, content_category
            )

    if not entry:
        return None

    if released_polls:
        spawn(_refresh_schedules(bot, released_polls))

    same_day = entry["role"] == "rider" and is_ride_day(ride_date)
    synced = True
    if syncs_to_sheets(content_category):
        sheet_action = mark_withdrawn_in_sheets if same_day else remove_from_sheets
        receipt = await sheet_action(
            member, announcement_id, entry["school"], entry["role"], entry["seats"],
            entry["phone"], entry["info"], entry["row_num"], content_category, entry["after_service"],
        )
        synced = sheet_confirmed(bot, announcement_id, receipt)

    if entry["role"] == "driver":
        spawn(_topup_drivers(bot, announcement_id))
    return {
        "entry": dict(entry),
        "content_category": content_category,
        "same_day": same_day,
        "sheet_synced": synced,
    }


async def post_withdraw_notice(bot, display_name, entry, content_category, removed_by=None):
    """Note in the withdraw channel, as the Withdraw button has always posted."""
    channel_id = int(os.getenv("WITHDRAW_CHANNEL_ID"))
    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception:
            print("Withdraw channel error.")
            return

    role, school, seats = entry["role"], entry["school"], entry["seats"]
    verb = f"was removed by {removed_by} (website) from" if removed_by else "withdrew from"
    text = f"{role[:1].upper() + role[1:]} {display_name} from {school} {verb} {ride_type_label(content_category)} rides"
    text += f" with {seats} seats." if role == "driver" else "."
    try:
        await channel.send(text)
    except Exception as e:
        print(f"Withdraw notice failed: {e}")
