import asyncio
import io
import os
import aiohttp
import traceback
from db import fetchall, fetchone
from time_utils import asks_after_service
from dotenv import load_dotenv
load_dotenv()

SCHOOL_CONFIG = [
    ("GT", "Georgia Tech"),
    ("Emory", "Emory"),
    ("GSU", "Georgia State"),
]
SHEET_SCHOOLS = [key for key, _ in SCHOOL_CONFIG]  # left-to-right block order, same as googleappscript.js

GOOGLE_URL = os.getenv("GOOGLE_URL")
_add = "add"
_delete = "delete"
_reset = "reset"
_replace = "replace"

# Apps Script itself finishes in 1-3s, but its reply (served via a redirect to
# script.googleusercontent.com) can be slow to come back. Give it room.
REQUEST_TIMEOUT = 30
RESYNC_TIMEOUT = 60


async def _post(payload, timeout=REQUEST_TIMEOUT, label="Sheets"):
    """POST one action to the Apps Script. Returns the reply text, or None if
    there was no reply (timeout / network error). A None does NOT mean Google
    skipped the write — it often completes anyway."""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
        try:
            async with session.post(GOOGLE_URL, json=payload, allow_redirects=True) as resp:
                return await resp.text()
        except asyncio.TimeoutError:
            print(f"⚠️ {label} timed out after {timeout}s ({payload.get('action')}, {payload.get('announcement_id')}).")
        except Exception as e:
            print(f"⚠️ {label} error: {e}")
            traceback.print_exc()
    return None


def sheet_reply_ok(text) -> bool:
    # Every success reply from googleappscript.js starts with ✅. Anything else
    # (no reply, an error, "⚠️ Ignored", an empty body from an outdated script
    # that doesn't know the action, a Google HTML error page) is not a success.
    return text is not None and "✅" in text and "Error" not in text


def sheet_reply_ignored(text) -> bool:
    return text is not None and "Ignored" in text


def _clean(value):
    return value[0] if type(value).__name__ == 'Record' else value


async def sync_to_sheets(member, announcement_id, school, role, seats, phone, info, count, content_category, after_service=None):
    """
    Sends a single user's ride entry to the Google Sheet.
    The Google Apps Script handles figuring out which columns to put it in.
    """
    _note_activity(announcement_id)
    payload = {
        "action": _add,
        "announcement_id": str(announcement_id),
        "school": str(school),
        "role": str(role.lower().strip()),
        "name": str(member.display_name),
        "seats": str(seats) if seats else "",
        "phone": str(phone),
        "info": str(info or ""),
        "after_service": str(after_service or ""),
        "content_category": str(_clean(content_category)),
        "count": str(_clean(count)),
    }
    return await _post(payload, label=f"Sheets Sync for {member.display_name}")


async def remove_from_sheets(member, announcement_id, school, role, seats, phone, info, count, content_category, after_service=None):
    _note_activity(announcement_id)
    payload = {
        "action": _delete,
        "announcement_id": str(announcement_id),
        "school": str(school),
        "role": str(role).lower().strip(),
        "name": str(member.display_name),
        "seats": str(seats) if seats else "",
        "phone": str(phone),
        "info": str(info or ""),
        "count": str(_clean(count)),
        "content_category": str(_clean(content_category)),
    }
    return await _post(payload, label=f"Sheets Delete for {member.display_name}")


async def mark_withdrawn_in_sheets(member, announcement_id, school, role, seats, phone, info, count, content_category, after_service=None):
    """
    Same-day withdrawal: keep the user's row in the sheet but overwrite their
    note with "WITHDRAWN" (so coordinators working off the printed sheet don't
    have every row below shift up on ride day).

    Reuses the normal "add" path, so no extra Apps Script action is required.
    """
    return await sync_to_sheets(
        member, announcement_id, school, role, seats, phone, "WITHDRAWN", count, content_category,
        after_service,
    )


async def trigger_sheet_reset(announcement_id, content_category) -> bool:
    payload = {
        "action": _reset,
        "announcement_id": str(announcement_id),
        "content_category": str(content_category)
    }
    text = await _post(payload, label="Sheets Reset")
    if sheet_reply_ok(text):
        print(f"✅ Reset Successful: {text}")
        return True
    print(f"❌ Reset Failed: {text}")
    return False


# ─────────────────────────────────────────────────────────────
# Full rebuild of a tab from the database (the source of truth)
# ─────────────────────────────────────────────────────────────
async def _member_name(guild, user_id):
    if guild is None:
        return f"Unknown ({user_id})"
    member = guild.get_member(user_id)
    if member is None:
        try:
            member = await guild.fetch_member(user_id)
        except Exception:
            member = None
    return member.display_name if member else f"Unknown ({user_id})"


async def build_sheet_rows(bot, announcement_id, content_category):
    """The whole tab as a 2-D grid, every entry at its own row_num — the same
    cells the per-signup "add" calls write (layout must match googleappscript.js)."""
    has_fr = asks_after_service(content_category)
    driver_w = 5 if has_fr else 4
    rider_w = 4 if has_fr else 3
    block_w = driver_w + rider_w + 1
    width = block_w * len(SHEET_SCHOOLS)

    rows = await fetchall(
        """
        SELECT user_id, school, role, seats, phone, info, row_num, after_service
        FROM ride_entries WHERE announcement_id=$1
        """,
        (announcement_id,),
    )
    guild = bot.get_guild(int(os.getenv("SERVER_ID")))

    height = max((r["row_num"] for r in rows), default=0)
    grid = [[""] * width for _ in range(height)]
    for r in rows:
        school = r["school"] if r["school"] in SHEET_SCHOOLS else SHEET_SCHOOLS[0]
        start = SHEET_SCHOOLS.index(school) * block_w
        row = grid[max(r["row_num"], 1) - 1]
        name = await _member_name(guild, r["user_id"])
        fr = r["after_service"] or ""
        if r["role"] == "driver":
            cells = [name, str(r["seats"]) if r["seats"] else "", r["phone"] or "", r["info"] or ""]
            if has_fr:
                cells.append(fr)
            row[start:start + driver_w] = cells
        else:
            cells = [name, r["phone"] or "", r["info"] or ""]
            if has_fr:
                cells.append(fr)
            row[start + driver_w:start + driver_w + rider_w] = cells
    return grid


async def resync_sheet(bot, announcement_id):
    """Rewrite the announcement's tab from the database and make the tab track
    this announcement. Returns the Apps Script reply (None if no reply)."""
    ann = await fetchone(
        "SELECT content_category FROM announcements WHERE id=$1 AND reactable=TRUE",
        (announcement_id,),
    )
    if not ann or not ann["content_category"]:
        return "Error: announcement not found or not reactable."
    category = ann["content_category"]
    grid = await build_sheet_rows(bot, announcement_id, category)
    payload = {
        "action": _replace,
        "announcement_id": str(announcement_id),
        "content_category": str(category),
        "rows": grid,
    }
    text = await _post(payload, timeout=RESYNC_TIMEOUT, label="Sheets Resync")
    print(f"[sheets] resync {announcement_id} ({category}, {len(grid)} rows): {text}")
    return text


async def is_active_announcement(announcement_id) -> bool:
    """True if this is the newest sent reactable announcement of its category,
    i.e. the one its sheet tab should be tracking. Rebuilding for an older one
    would hijack the tab from the current week."""
    row = await fetchone(
        """
        SELECT a.id = (
            SELECT b.id FROM announcements b
            WHERE b.content_category = a.content_category
              AND b.reactable = TRUE
              AND b.state IN ('sent', 'closed')
            ORDER BY b.send_at DESC
            LIMIT 1
        ) AS active
        FROM announcements a
        WHERE a.id = $1 AND a.reactable = TRUE
        """,
        (announcement_id,),
    )
    return bool(row and row["active"])


# Background self-heal: after any failed / unanswered sheet request, rebuild the
# tab from the DB a few seconds later. Bursts collapse into one rebuild; a
# signup that lands while a rebuild is in flight triggers one more pass.
RESYNC_DELAY = 5
RESYNC_RETRY_DELAY = 30
RESYNC_MAX_ATTEMPTS = 5

_resync_running = set()
_resync_dirty = set()
_resync_tasks = set()


def _note_activity(announcement_id):
    aid = str(announcement_id)
    if aid in _resync_running:
        _resync_dirty.add(aid)


def schedule_resync(bot, announcement_id):
    aid = str(announcement_id)
    if aid in _resync_running:
        _resync_dirty.add(aid)
        return
    _resync_running.add(aid)
    task = asyncio.create_task(_resync_worker(bot, announcement_id, aid))
    _resync_tasks.add(task)
    task.add_done_callback(_resync_tasks.discard)


async def _resync_worker(bot, announcement_id, aid):
    try:
        attempts = 0
        delay = RESYNC_DELAY
        while attempts < RESYNC_MAX_ATTEMPTS:
            _resync_dirty.discard(aid)
            await asyncio.sleep(delay)
            # Checked after the wait: a just-sent announcement may not be marked
            # 'sent' yet, and a newer one may have taken over the tab meanwhile.
            if not await is_active_announcement(announcement_id):
                return
            attempts += 1
            text = await resync_sheet(bot, announcement_id)
            if not sheet_reply_ok(text):
                delay = RESYNC_RETRY_DELAY
                continue
            if aid not in _resync_dirty:
                return
            delay = RESYNC_DELAY
        print(f"❌ [sheets] gave up resyncing {aid} after {attempts} attempts")
    except Exception as e:
        print(f"❌ [sheets] resync worker error for {aid}: {e}")
        traceback.print_exc()
    finally:
        _resync_running.discard(aid)


async def get_pasteable_text(bot, announcement_id) -> str:
    rows = await fetchall(
        "SELECT user_id, school, role, seats, phone, info, after_service FROM ride_entries WHERE announcement_id=$1",
        (announcement_id,)
    )
    cat = await fetchone("SELECT content_category FROM announcements WHERE id=$1", (announcement_id,))
    # Sunday Service sheets have an extra F/R column for drivers and riders
    with_fr = asks_after_service(cat["content_category"] if cat else None)

    organized = {k: {"drivers": [], "riders": []} for k, _ in SCHOOL_CONFIG}
    guild = bot.get_guild(int(os.getenv("SERVER_ID")))

    for uid, school, role, seats, phone, info, after_service in rows:
        if school not in organized or not guild:
            continue

        member = guild.get_member(uid)
        if member is None:
            try:
                member = await guild.fetch_member(uid)
            except Exception:
                continue  # skip users not in server

        name = member.display_name

        fr = after_service or ""
        if role == "driver":
            organized[school]["drivers"].append((name, seats, phone, info, fr))
        else:
            organized[school]["riders"].append((name, phone, info, fr))

    output = io.StringIO()

    max_rows = max(
        max(len(v["drivers"]), len(v["riders"]))
        for v in organized.values()
    )

    for i in range(max_rows):
        row_parts = []

        for key, _ in SCHOOL_CONFIG:
            drivers = organized[key]["drivers"]
            riders = organized[key]["riders"]

            d_name, d_seats, d_phone, d_info, d_fr = ("", "", "", "", "")
            r_name, r_phone, r_info, r_fr = ("", "", "", "")

            if i < len(drivers):
                d_name, d_seats, d_phone, d_info, d_fr = drivers[i]
                d_info = d_info or "" # If d_info is null, d_info = ""
            if i < len(riders):
                r_name, r_phone, r_info, r_fr = riders[i]
                r_info = r_info or ""

            # Must match the column layout in googleappscript.js
            if with_fr:
                row_parts += [d_name, str(d_seats) if d_seats else "", d_phone, d_info, d_fr,
                              r_name, r_phone, r_info, r_fr, ""]
            else:
                row_parts += [d_name, str(d_seats) if d_seats else "", d_phone, d_info,
                              r_name, r_phone, r_info, ""]

        output.write("\t".join(row_parts) + "\n")

    return output.getvalue()
