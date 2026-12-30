"""Weekly service series: each Friday PM / Sunday Service ride gets three linked
announcements (open signup post, reminder, recap) built from a template.

- Templates live in the service_templates table, seeded from
  service_templates.py; the admin website can edit them.
- A service_weeks row records each week (made automatically or by hand), its
  template type and on-site POC. Skipped weeks keep their row so the
  automation doesn't bring them back.
- When a section is turned on (weekly_settings), ensure_weeks() creates the
  next week's series about a week before its first post goes out.
"""

import uuid
from datetime import date, datetime, timedelta

from db import execute, fetchall, fetchone, transaction
from service_templates import SERVICE_TEMPLATES
from time_utils import EASTERN, combine_eastern_to_utc, fmt_ride_date, now

SLOTS = ("open", "reminder", "recap")
# Sections: F = Friday PM, S = Sunday Service, E = Special Events (Upper Room)
SECTION_FOR_TYPE = {"F": "F", "SJ": "S", "SC": "S", "UR": "E"}
TYPES_FOR_SECTION = {"F": ("F",), "S": ("SJ", "SC"), "E": ("UR",)}
RIDE_WEEKDAY = {"F": 4, "S": 6, "E": 5}  # Python weekday(): Friday=4, Saturday=5, Sunday=6
CATEGORY_FOR_SECTION = {"F": "F", "S": "S", "E": "E"}
TYPE_LABELS = {t: tpl["label"] for t, tpl in SERVICE_TEMPLATES.items()}

# Create a week's series once its first post is at most this far away
LOOKAHEAD = timedelta(days=7)
POC_PLACEHOLDER = "TBD"


class WeeklyError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# ─────────────────────────────────────────────────────────────
# Templates
# ─────────────────────────────────────────────────────────────
async def seed_templates():
    """Copy service_templates.py into the table. Existing rows (possibly edited
    on the website) are left alone."""
    rows = []
    for type_, tpl in SERVICE_TEMPLATES.items():
        for slot in SLOTS:
            s = tpl["slots"][slot]
            rows.append((type_, slot, s["title"], s["body"], s["reactable"],
                         s["send_offset_days"], s["send_time"], s["end_offset_days"], s["end_time"]))
    async with transaction() as conn:
        await conn.executemany(
            """
            INSERT INTO service_templates
                (type, slot, title, body, reactable, send_offset_days, send_time, end_offset_days, end_time)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            ON CONFLICT (type, slot) DO NOTHING
            """,
            rows,
        )


async def load_template(type_) -> dict:
    rows = await fetchall("SELECT * FROM service_templates WHERE type=$1", (type_,))
    slots = {r["slot"]: dict(r) for r in rows}
    if set(slots) != set(SLOTS):
        # Not seeded yet (e.g. first run): fall back to the code copy
        tpl = SERVICE_TEMPLATES[type_]
        slots = {slot: dict(tpl["slots"][slot]) for slot in SLOTS}
    return slots


def poc_text(poc) -> str:
    return poc.strip() if poc and poc.strip() else POC_PLACEHOLDER


def render(text: str, ride_date, poc) -> str:
    # Plain replace, not str.format: edited templates may contain other braces
    return text.replace("{date}", fmt_ride_date(ride_date)).replace("{poc}", poc_text(poc))


def slot_times(slot: dict, ride_date):
    send_at = combine_eastern_to_utc(ride_date + timedelta(days=slot["send_offset_days"]), slot["send_time"])
    end_at = combine_eastern_to_utc(ride_date + timedelta(days=slot["end_offset_days"]), slot["end_time"])
    return send_at, end_at


# ─────────────────────────────────────────────────────────────
# Weeks
# ─────────────────────────────────────────────────────────────
def _check_type_date(type_, ride_date):
    if type_ not in SECTION_FOR_TYPE:
        raise WeeklyError("type", f"Type must be one of: {', '.join(SECTION_FOR_TYPE)}.")
    section = SECTION_FOR_TYPE[type_]
    if ride_date.weekday() != RIDE_WEEKDAY[section]:
        needed = {"F": "Friday", "S": "Sunday", "E": "Saturday"}[section]
        raise WeeklyError(
            "ride_date", f"{ride_date} is a {ride_date.strftime('%A')}, but {TYPE_LABELS[type_]} must fall on a {needed}."
        )
    return section


async def _insert_posts(conn, week_id, type_, ride_date, poc, slots=SLOTS) -> list[dict]:
    """Posts whose window is already over are left out; one whose send time has
    passed but is still open (a week made late) goes out straight away."""
    tpl = await load_template(type_)
    created = []
    for slot in slots:
        s = tpl[slot]
        send_at, end_at = slot_times(s, ride_date)
        if end_at <= now():
            continue
        aid = str(uuid.uuid4())
        await conn.execute(
            """
            INSERT INTO announcements
                (id, title, content, content_category, send_at, end_at, state, reactable, ride_date,
                 service_week_id, series_slot)
            VALUES ($1, $2, $3, $4, $5, $6, 'scheduled', $7, $8, $9, $10)
            """,
            aid, render(s["title"], ride_date, poc), render(s["body"], ride_date, poc),
            CATEGORY_FOR_SECTION[SECTION_FOR_TYPE[type_]], send_at, end_at, s["reactable"], ride_date,
            week_id, slot,
        )
        created.append({"slot": slot, "id": aid, "send_at": send_at})
    return created


async def create_week(ride_date, type_, poc=None, created_by="auto") -> dict:
    """Create a week's three posts. Fails if that week already has a live
    series; a skipped week is brought back."""
    section = _check_type_date(type_, ride_date)
    async with transaction() as conn:
        existing = await conn.fetchrow(
            "SELECT id, status FROM service_weeks WHERE section=$1 AND ride_date=$2 FOR UPDATE",
            section, ride_date,
        )
        if existing:
            live = await conn.fetchval(
                "SELECT COUNT(*) FROM announcements WHERE service_week_id=$1", existing["id"]
            )
            if existing["status"] == "active" and live:
                raise WeeklyError(
                    "exists", f"The {fmt_ride_date(ride_date)} series already exists. Edit it on the website.", 409
                )
            week_id = existing["id"]
            await conn.execute(
                "UPDATE service_weeks SET type=$2, poc=$3, status='active', created_by=$4 WHERE id=$1",
                week_id, type_, poc, created_by,
            )
        else:
            week_id = uuid.uuid4()
            await conn.execute(
                """
                INSERT INTO service_weeks (id, section, ride_date, type, poc, created_by)
                VALUES ($1, $2, $3, $4, $5, $6)
                """,
                week_id, section, ride_date, type_, poc, created_by,
            )
        created = await _insert_posts(conn, week_id, type_, ride_date, poc)
    return {"week_id": str(week_id), "created": created}


async def get_week(week_id):
    row = await fetchone("SELECT * FROM service_weeks WHERE id=$1", (week_id,))
    if not row:
        raise WeeklyError("not_found", "Week not found.", 404)
    return row


async def week_posts(week_id):
    return await fetchall(
        "SELECT id, state, title, content, series_slot FROM announcements WHERE service_week_id=$1",
        (week_id,),
    )


async def set_poc(bot, week_id, poc) -> dict:
    """Swap the POC into every post of the week (sent ones are edited in
    Discord too). Only the 'Onsite POC: …' line is touched, so hand edits to
    the rest of the text survive."""
    import announcement_service  # avoid an import cycle at load time

    week = await get_week(week_id)
    old_line = f"Onsite POC: {poc_text(week['poc'])}"
    new_line = f"Onsite POC: {poc_text(poc)}"
    updated, missing = 0, 0
    for post in await week_posts(week_id):
        if old_line not in post["content"]:
            missing += 1
            continue
        content = post["content"].replace(old_line, new_line)
        if post["state"] == "scheduled":
            await execute("UPDATE announcements SET content=$1 WHERE id=$2", (content, post["id"]))
        else:
            await announcement_service.edit_announcement(bot, post["id"], {"content": content})
        updated += 1
    clean = poc.strip() if poc and poc.strip() else None
    await execute("UPDATE service_weeks SET poc=$1 WHERE id=$2", (clean, week_id))
    return {"updated": updated, "not_found_in": missing}


async def set_type(week_id, type_) -> dict:
    """Switch a Sunday between Joint and College. Rebuilds the week's posts from
    the new template, so it's only allowed before anything has posted."""
    week = await get_week(week_id)
    if type_ not in TYPES_FOR_SECTION[week["section"]]:
        raise WeeklyError("type", f"Type must be one of: {', '.join(TYPES_FOR_SECTION[week['section']])}.")
    if type_ == week["type"]:
        return {"rebuilt": 0}
    posts = await week_posts(week_id)
    if any(p["state"] != "scheduled" for p in posts):
        raise WeeklyError("posted", "Part of this week has already posted, so its type can't change. Edit the text instead.", 409)
    async with transaction() as conn:
        await conn.execute("DELETE FROM announcements WHERE service_week_id=$1", week_id)
        await conn.execute("UPDATE service_weeks SET type=$2 WHERE id=$1", week_id, type_)
        created = await _insert_posts(conn, week_id, type_, week["ride_date"], week["poc"])
    return {"rebuilt": len(created)}


async def skip_week(week_id) -> dict:
    """Cancel the week's posts that haven't gone out. Posted ones stay."""
    await get_week(week_id)
    async with transaction() as conn:
        removed = await conn.fetch(
            "DELETE FROM announcements WHERE service_week_id=$1 AND state='scheduled' RETURNING id", week_id
        )
        await conn.execute("UPDATE service_weeks SET status='skipped' WHERE id=$1", week_id)
    return {"unscheduled": len(removed)}


async def cancel_week(bot, week_id, by, reason=None, notify=True) -> dict:
    """Cancel the week's ride at any point: posts that haven't gone out are
    unscheduled, posted ones are marked cancelled in Discord (and everyone
    signed up is messaged). The week stays skipped so it isn't recreated."""
    import announcement_service  # avoid an import cycle at load time

    reason = announcement_service.clean_reason(reason)
    await get_week(week_id)
    result = await skip_week(week_id)
    posted = await fetchall(
        """
        SELECT id FROM announcements
        WHERE service_week_id=$1 AND state<>'scheduled' AND cancelled_at IS NULL
        ORDER BY (series_slot='open') DESC, send_at
        """,
        (week_id,),
    )
    notified, not_reached = 0, []
    for p in posted:
        try:
            r = await announcement_service.cancel(bot, p["id"], by, reason, notify)
        except announcement_service.AnnouncementError as e:
            if e.code == "already_cancelled":
                continue
            raise
        notified += r["notified"]
        not_reached += r["not_reached"]
    return {"unscheduled": result["unscheduled"], "cancelled": len(posted),
            "notified": notified, "not_reached": not_reached}


async def restore_week(week_id) -> dict:
    """Bring a skipped week back: recreate its missing posts that haven't ended."""
    week = await get_week(week_id)
    if week["status"] != "skipped":
        raise WeeklyError("not_skipped", "This week isn't skipped.", 409)
    if await fetchone(
        "SELECT 1 FROM announcements WHERE service_week_id=$1 AND cancelled_at IS NOT NULL", (week_id,)
    ):
        raise WeeklyError(
            "cancelled",
            "This ride was cancelled after it posted. Delete the cancelled posts first, then restore the week.",
            409,
        )
    have = {p["series_slot"] for p in await week_posts(week_id)}
    missing = [slot for slot in SLOTS if slot not in have]
    async with transaction() as conn:
        await conn.execute("UPDATE service_weeks SET status='active' WHERE id=$1", week_id)
        created = await _insert_posts(
            conn, week_id, week["type"], week["ride_date"], week["poc"], slots=missing
        )
    return {"restored": len(created)}


# ─────────────────────────────────────────────────────────────
# Automation
# ─────────────────────────────────────────────────────────────
def upcoming_ride_dates(section, today: date, count=3):
    days_ahead = (RIDE_WEEKDAY[section] - today.weekday()) % 7
    first = today + timedelta(days=days_ahead)
    return [first + timedelta(weeks=i) for i in range(count)]


async def ensure_weeks() -> list[dict]:
    """For each section that's on, create the next week's series once its first
    post is within LOOKAHEAD. A week whose first post time has already passed
    is left alone (turning the automation on mid-week starts with next week)."""
    made = []
    current = now()
    today = current.astimezone(EASTERN).date()
    for setting in await fetchall("SELECT * FROM weekly_settings WHERE enabled"):
        section, type_ = setting["section"], setting["default_type"]
        tpl = await load_template(type_)
        for ride_date in upcoming_ride_dates(section, today):
            first_send, _ = slot_times(tpl["open"], ride_date)
            if first_send <= current or first_send - current > LOOKAHEAD:
                continue
            if await fetchone(
                "SELECT 1 FROM service_weeks WHERE section=$1 AND ride_date=$2", (section, ride_date)
            ):
                continue
            try:
                result = await create_week(ride_date, type_, None, "auto")
                made.append({"section": section, "ride_date": str(ride_date), **result})
                print(f"[weekly] created {type_} series for {ride_date}")
            except WeeklyError as e:
                print(f"[weekly] couldn't create {type_} series for {ride_date}: {e.message}")
    return made


_last_check = None
CHECK_EVERY = timedelta(seconds=60)


async def maybe_ensure_weeks():
    """Called from the scheduler loop; does the work at most once a minute."""
    global _last_check
    if _last_check and now() - _last_check < CHECK_EVERY:
        return
    _last_check = now()
    try:
        await ensure_weeks()
    except Exception as e:
        print(f"[weekly] error: {e}")
