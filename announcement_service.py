"""Announcement actions shared by the slash commands (bot.py / views.py) and
the admin website's API (bot_api.py)."""

import os
import uuid
from datetime import date, datetime, timedelta

from db import execute, fetchall, fetchone
from dashboard import refresh_dashboard_for_announcement
from time_utils import (
    ANNOUNCEMENT_CATEGORIES, EASTERN, UTC,
    fmt_ride_date, format_close_time, now, ride_type_for_date, ride_type_label,
)

PUBLIC_CHANNEL_ID = int(os.getenv("PUBLIC_CHANNEL_ID"))

TITLE_MAX = 256
CONTENT_MAX = 4000


class AnnouncementError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# ─────────────────────────────────────────────────────────────
# Parsing / validation
# ─────────────────────────────────────────────────────────────
def parse_eastern(value, field) -> datetime:
    """'YYYY-MM-DD HH:MM' or ISO 8601. A time without an offset is US/Eastern,
    the same as the slash commands. Returns an aware UTC datetime."""
    if not isinstance(value, str) or not value.strip():
        raise AnnouncementError(field, f"`{field}` is required.")
    try:
        dt = datetime.fromisoformat(value.strip().replace(" ", "T", 1))
    except ValueError:
        raise AnnouncementError(field, f"`{field}` must look like 2026-01-06 15:30 (US/Eastern).")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=EASTERN)
    return dt.astimezone(UTC)


def parse_ride_date(value):
    if value in (None, ""):
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise AnnouncementError("ride_date", "`ride_date` must look like 2026-09-06.")


def check_ride_date(ride_date, content_category, reactable):
    """Same rules as /announcement_create and its modal."""
    if ride_date is None:
        return
    if not reactable:
        raise AnnouncementError("ride_date", "Only signup (reactable) announcements can have a ride date.")
    expected = ride_type_for_date(ride_date)
    if expected is None:
        raise AnnouncementError(
            "ride_date",
            f"{ride_date} is a {ride_date.strftime('%A')}. A ride date must be a Friday (Friday PM) "
            "or a Sunday (Sunday Service).",
        )
    if content_category == "E":
        raise AnnouncementError("ride_date", "Special Event announcements can't have a ride date.")
    if content_category and expected != content_category:
        raise AnnouncementError(
            "ride_date",
            f"{ride_date} is a {ride_date.strftime('%A')} ({ride_type_label(expected)}), "
            f"but the category is {ride_type_label(content_category)}.",
        )


def _check_text(title, content):
    if not title or not title.strip():
        raise AnnouncementError("title", "Title is required.")
    if len(title) > TITLE_MAX:
        raise AnnouncementError("title", f"Title is limited to {TITLE_MAX} characters.")
    if not content or not content.strip():
        raise AnnouncementError("content", "Body is required.")
    if len(content) > CONTENT_MAX:
        raise AnnouncementError("content", f"Body is limited to {CONTENT_MAX} characters.")


def _check_category(content_category, reactable):
    if reactable and content_category not in ANNOUNCEMENT_CATEGORIES:
        raise AnnouncementError("content_category", "Signup announcements need a category: F, S or E.")
    return content_category if reactable else None


# ─────────────────────────────────────────────────────────────
# Create
# ─────────────────────────────────────────────────────────────
async def create_announcement(title, content, content_category, send_at, end_at, reactable, ride_date=None) -> str:
    """Insert a scheduled announcement; the scheduler posts it at send_at."""
    reactable = bool(reactable)
    _check_text(title, content)
    content_category = _check_category(content_category, reactable)
    send_at_dt = parse_eastern(send_at, "send_at")
    end_at_dt = parse_eastern(end_at, "end_at")
    if end_at_dt < send_at_dt:
        raise AnnouncementError("end_at", "`end_at` must be the same as or after `send_at`.")
    ride_date = parse_ride_date(ride_date)
    check_ride_date(ride_date, content_category, reactable)

    aid = str(uuid.uuid4())
    await execute(
        """
        INSERT INTO announcements (
            id, title, send_at, end_at, content, content_category, reactable, state, ride_date
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, 'scheduled', $8)
        """,
        (aid, title, send_at_dt, end_at_dt, content, content_category, reactable, ride_date),
    )
    return aid


async def create_service_series(ride_date, service_type, onsite_poc, created_by="slash command") -> list[dict]:
    """The 3 linked weekly announcements (open / reminder / recap) from one date
    and service type, as /announcement_service does. Recorded as a service week
    so the weekly automation won't make a duplicate."""
    import weekly  # weekly imports this module lazily too

    rd = parse_ride_date(ride_date)
    if rd is None:
        raise AnnouncementError("ride_date", "`ride_date` is required.")
    try:
        result = await weekly.create_week(rd, service_type, onsite_poc, created_by)
    except weekly.WeeklyError as e:
        raise AnnouncementError(e.code, e.message, e.status)
    return result["created"]


# ─────────────────────────────────────────────────────────────
# Edit
# ─────────────────────────────────────────────────────────────
CANCELLED_LINE = "❌ **This ride has been cancelled.**"


def cancelled_header(title, reason=None) -> str:
    line = CANCELLED_LINE + (f" {reason.strip()}" if reason and reason.strip() else "")
    return f"**{title}**\n{line}"


async def _public_channel(bot):
    public_ch = bot.get_channel(PUBLIC_CHANNEL_ID)
    if not public_ch:
        try:
            public_ch = await bot.fetch_channel(PUBLIC_CHANNEL_ID)
        except Exception:
            return None
    return public_ch


async def refresh_public_message(bot, announcement_id):
    """Re-render the posted Discord message from the database."""
    row = await fetchone(
        """
        SELECT message_id, title, content, reactable, end_at, cancelled_at, cancel_reason
        FROM announcements WHERE id=$1
        """,
        (announcement_id,),
    )
    if not row or not row["message_id"]:
        return
    public_ch = await _public_channel(bot)
    if not public_ch:
        return
    if row["cancelled_at"]:
        header = cancelled_header(row["title"], row["cancel_reason"])
    else:
        header = f"**{row['title']}**"
        if row["reactable"]:
            header += f"\n{format_close_time(row['end_at'])}"
    try:
        msg = await public_ch.fetch_message(row["message_id"])
        if row["cancelled_at"]:
            await msg.edit(content=f"{header}\n\n{row['content']}", view=None)
        else:
            await msg.edit(content=f"{header}\n\n{row['content']}")
    except Exception as e:
        print(f"[announcements] public message refresh failed for {announcement_id}: {e}")


async def save_edit(bot, announcement_id, title, content, content_category):
    """The /announcement_edit modal: new title, body and category for a sent or
    closed announcement, then update Discord."""
    await execute(
        "UPDATE announcements SET title=$1, content=$2, content_category=$3 WHERE id=$4",
        (title, content, content_category, announcement_id),
    )
    row = await fetchone("SELECT reactable FROM announcements WHERE id=$1", (announcement_id,))
    if row:
        await refresh_public_message(bot, announcement_id)
        if row["reactable"]:
            await refresh_dashboard_for_announcement(bot, announcement_id)


# Which fields can change in each state
EDITABLE = {
    "scheduled": {"title", "content", "content_category", "send_at", "end_at", "reactable", "ride_date"},
    # end_at can move while signups are open (pushing the close later or sooner)
    "sent": {"title", "content", "content_category", "end_at"},
    "closed": {"title", "content", "content_category"},
}


async def edit_announcement(bot, announcement_id, changes: dict):
    row = await fetchone(
        """
        SELECT state, title, content, content_category, send_at, end_at, reactable, ride_date
        FROM announcements WHERE id=$1
        """,
        (announcement_id,),
    )
    if not row:
        raise AnnouncementError("not_found", "Announcement not found.", 404)
    state = row["state"]

    not_allowed = set(changes) - EDITABLE[state]
    if not_allowed:
        raise AnnouncementError(
            "not_editable", f"Can't change {', '.join(sorted(not_allowed))} on a {state} announcement.", 409
        )

    new = dict(row)
    new.update({k: v for k, v in changes.items() if k in ("title", "content", "content_category")})
    if "reactable" in changes:
        new["reactable"] = bool(changes["reactable"])
    if "send_at" in changes:
        new["send_at"] = parse_eastern(changes["send_at"], "send_at")
    if "end_at" in changes:
        new["end_at"] = parse_eastern(changes["end_at"], "end_at")
    if "ride_date" in changes:
        new["ride_date"] = parse_ride_date(changes["ride_date"])

    _check_text(new["title"], new["content"])
    new["content_category"] = _check_category(new["content_category"], new["reactable"])
    if new["end_at"] < new["send_at"]:
        raise AnnouncementError("end_at", "`end_at` must be the same as or after `send_at`.")
    if state == "sent" and "end_at" in changes and new["end_at"] <= now():
        raise AnnouncementError("end_at", "To close signups now, use Close instead.")
    # Only when something it depends on changes: weekly reminder/recap posts
    # carry their series' ride_date without being signup posts.
    if changes.keys() & {"ride_date", "reactable", "content_category"}:
        check_ride_date(new["ride_date"], new["content_category"], new["reactable"])

    await execute(
        """
        UPDATE announcements
        SET title=$2, content=$3, content_category=$4, send_at=$5, end_at=$6, reactable=$7, ride_date=$8
        WHERE id=$1
        """,
        (announcement_id, new["title"], new["content"], new["content_category"], new["send_at"],
         new["end_at"], new["reactable"], new["ride_date"]),
    )

    if state in ("sent", "closed"):
        await refresh_public_message(bot, announcement_id)
        if new["reactable"]:
            await refresh_dashboard_for_announcement(bot, announcement_id)


# ─────────────────────────────────────────────────────────────
# Close / delete
# ─────────────────────────────────────────────────────────────
async def close_now(announcement_id):
    """Close signups now. Moves end_at to now; the scheduler (1s loop) then runs
    the normal close: locks the buttons, edits the post, refreshes the dashboard
    and sends any driver shortfall alert."""
    row = await fetchone("SELECT state FROM announcements WHERE id=$1", (announcement_id,))
    if not row:
        raise AnnouncementError("not_found", "Announcement not found.", 404)
    if row["state"] != "sent":
        raise AnnouncementError("not_open", f"Only open announcements can be closed (this one is {row['state']}).", 409)
    await execute("UPDATE announcements SET end_at=NOW() WHERE id=$1", (announcement_id,))


async def delete(bot, announcement_id):
    """Unschedule a scheduled announcement, or delete a sent/closed one with its
    post, dashboard and signups."""
    from scheduler import delete_announcement  # scheduler imports views → circular

    row = await fetchone("SELECT state FROM announcements WHERE id=$1", (announcement_id,))
    if not row:
        raise AnnouncementError("not_found", "Announcement not found.", 404)
    if row["state"] == "scheduled":
        await execute("DELETE FROM announcements WHERE id=$1", (announcement_id,))
    else:
        await delete_announcement(bot, announcement_id)


# ─────────────────────────────────────────────────────────────
# Cancel a ride
# ─────────────────────────────────────────────────────────────
REASON_MAX = 300


def clean_reason(reason) -> str | None:
    if reason is None:
        return None
    if not isinstance(reason, str):
        raise AnnouncementError("reason", "The reason must be text.")
    reason = reason.strip()
    if len(reason) > REASON_MAX:
        raise AnnouncementError("reason", f"Keep the reason under {REASON_MAX} characters.")
    return reason or None


def ride_label(title, ride_date) -> str:
    return f"{title} ({fmt_ride_date(ride_date)})" if ride_date else title


async def _send_admin_note(bot, text):
    channel_id = int(os.getenv("ADMIN_CHANNEL_ID") or 0)
    ch = bot.get_channel(channel_id)
    if not ch:
        try:
            ch = await bot.fetch_channel(channel_id)
        except Exception:
            return
    try:
        await ch.send(text)
    except Exception as e:
        print(f"[announcements] admin note failed: {e}")


async def cancel(bot, announcement_id, by, reason=None, notify=True, admin_note=True) -> dict:
    """Cancel a ride at any point.

    - Not posted yet: it's unscheduled (deleted), nobody is told.
    - Posted (open or closed): the post stays but says the ride is cancelled
      and loses its buttons, signups close, and everyone signed up gets a DM
      (unless notify is False). The roster is kept for reference.
    """
    reason = clean_reason(reason)
    row = await fetchone(
        """
        SELECT state, title, reactable, ride_date, message_id, cancelled_at
        FROM announcements WHERE id=$1
        """,
        (announcement_id,),
    )
    if not row:
        raise AnnouncementError("not_found", "Announcement not found.", 404)
    if row["cancelled_at"]:
        raise AnnouncementError("already_cancelled", "This ride is already cancelled.", 409)

    if row["state"] == "scheduled":
        await execute("DELETE FROM announcements WHERE id=$1 AND state='scheduled'", (announcement_id,))
        return {"unscheduled": True, "notified": 0, "not_reached": []}

    await execute(
        """
        UPDATE announcements
        SET state='closed', end_at=GREATEST(send_at, LEAST(end_at, NOW())),
            cancelled_at=NOW(), cancelled_by=$2, cancel_reason=$3
        WHERE id=$1
        """,
        (announcement_id, by, reason),
    )
    await refresh_public_message(bot, announcement_id)

    notified, not_reached = 0, []
    if row["reactable"]:
        await refresh_dashboard_for_announcement(bot, announcement_id)
        if notify:
            label = ride_label(row["title"], row["ride_date"])
            text = f"❌ **{label}** has been cancelled."
            if reason:
                text += f"\n{reason}"
            text += "\nYou don't need to do anything. Sorry for the change!"
            entries = await fetchall(
                "SELECT user_id FROM ride_entries WHERE announcement_id=$1", (announcement_id,)
            )
            for e in entries:
                uid = e["user_id"]
                try:
                    user = bot.get_user(uid) or await bot.fetch_user(uid)
                    await user.send(text)
                    notified += 1
                except Exception:
                    not_reached.append(uid)

    if admin_note and row["reactable"]:
        lines = [f"❌ **Ride cancelled · {ride_label(row['title'], row['ride_date'])}** by {by}"]
        if reason:
            lines.append(f"Reason: {reason}")
        if notify:
            lines.append(f"Messaged {notified} people who signed up.")
            if not_reached:
                lines.append(f"⚠️ Couldn't DM {len(not_reached)} (DMs closed): "
                             + ", ".join(f"<@{u}>" for u in not_reached))
        await _send_admin_note(bot, "\n".join(lines))

    return {"unscheduled": False, "notified": notified, "not_reached": [str(u) for u in not_reached]}
