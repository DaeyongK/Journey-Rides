"""Internal HTTP API for the admin website (journey-rides-web).

Runs inside the bot's event loop and is reached only over Railway's private
network. Every request needs `Authorization: Bearer <BOT_API_SECRET>`, and
names the website admin in `X-Admin-User`.

Each endpoint is a thin wrapper around the same functions the Discord
buttons and slash commands use (signups.py, announcement_service.py).
"""

import hmac
import os
import traceback
import uuid

from aiohttp import web

import announcement_service
import availability
import signups
import weekly
from announcement_service import AnnouncementError
from availability import AvailabilityError
from dashboard import refresh_dashboard_for_announcement
from db import fetchone
from exporter import resync_sheet, sheet_reply_ok
from signups import SignupError
from weekly import WeeklyError
from views import get_school

API_SECRET = os.getenv("BOT_API_SECRET", "")
API_PORT = int(os.getenv("BOT_API_PORT", "8080"))
SERVER_ID = int(os.getenv("SERVER_ID"))

_runner: web.AppRunner | None = None


def _error(status, code, message):
    return web.json_response({"error": code, "message": message}, status=status)


@web.middleware
async def _middleware(request, handler):
    supplied = request.headers.get("Authorization", "").encode()
    if not hmac.compare_digest(supplied, f"Bearer {API_SECRET}".encode()):
        return _error(401, "unauthorized", "Missing or wrong API secret.")
    if request.path != "/health" and not request.app["bot"].is_ready():
        return _error(503, "discord_not_ready", "The bot isn't connected to Discord yet.")
    try:
        return await handler(request)
    except (SignupError, AnnouncementError, WeeklyError, AvailabilityError) as e:
        return _error(e.status, e.code, e.message)
    except web.HTTPException:
        raise
    except Exception:
        traceback.print_exc()
        return _error(500, "internal", "Something went wrong in the bot. Check its logs.")


# ─────────────────────────────────────────────────────────────
# Request helpers
# ─────────────────────────────────────────────────────────────
async def _json(request) -> dict:
    if not request.can_read_body:
        return {}
    try:
        body = await request.json()
    except ValueError:
        raise AnnouncementError("bad_json", "Request body must be JSON.")
    if not isinstance(body, dict):
        raise AnnouncementError("bad_json", "Request body must be a JSON object.")
    return body


def _announcement_id(request) -> uuid.UUID:
    try:
        return uuid.UUID(request.match_info["announcement_id"])
    except ValueError:
        raise AnnouncementError("not_found", "Announcement not found.", 404)


def _user_id(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise SignupError("user_id", "user_id must be a Discord user ID.")


def _admin(request) -> str:
    return request.headers.get("X-Admin-User") or "an admin"


async def _member(bot, user_id):
    guild = bot.get_guild(SERVER_ID)
    if guild is None:
        return None
    member = guild.get_member(user_id)
    if member is None:
        try:
            member = await guild.fetch_member(user_id)
        except Exception:
            member = None
    return member


async def _member_or_name(bot, user_id):
    """For removals: the member if still in the server, else their last known name."""
    member = await _member(bot, user_id)
    if member is not None:
        return member
    row = await fetchone("SELECT display_name FROM members WHERE user_id=$1", (user_id,))
    return signups.Named(user_id, row["display_name"] if row else f"Unknown ({user_id})")


async def _reactable(announcement_id):
    row = await fetchone(
        "SELECT state, content_category, cancelled_at FROM announcements WHERE id=$1 AND reactable=TRUE",
        (announcement_id,),
    )
    if not row:
        raise SignupError("not_found", "Announcement not found or doesn't take signups.", 404)
    return row


# ─────────────────────────────────────────────────────────────
# Health
# ─────────────────────────────────────────────────────────────
async def health(request):
    return web.json_response({
        "ok": True,
        "discord_ready": request.app["bot"].is_ready(),
        "guild_id": str(SERVER_ID),
    })


# ─────────────────────────────────────────────────────────────
# Announcements
# ─────────────────────────────────────────────────────────────
async def create_announcement(request):
    body = await _json(request)
    aid = await announcement_service.create_announcement(
        title=body.get("title"),
        content=body.get("content"),
        content_category=body.get("content_category"),
        send_at=body.get("send_at"),
        end_at=body.get("end_at"),
        reactable=body.get("reactable", True),
        ride_date=body.get("ride_date"),
    )
    return web.json_response({"id": aid}, status=201)


async def create_series(request):
    body = await _json(request)
    created = await announcement_service.create_service_series(
        body.get("ride_date"), body.get("type"), body.get("onsite_poc") or None, _admin(request)
    )
    return web.json_response(
        {"created": [{**c, "send_at": c["send_at"].isoformat()} for c in created]}, status=201
    )


# ─────────────────────────────────────────────────────────────
# Weekly series
# ─────────────────────────────────────────────────────────────
def _week_id(request) -> uuid.UUID:
    try:
        return uuid.UUID(request.match_info["week_id"])
    except ValueError:
        raise WeeklyError("not_found", "Week not found.", 404)


async def edit_week(request):
    """{poc} and/or {type} (Sunday: SJ / SC)."""
    week_id = _week_id(request)
    body = await _json(request)
    result = {}
    if "type" in body:
        result.update(await weekly.set_type(week_id, body["type"]))
    if "poc" in body:
        result.update(await weekly.set_poc(request.app["bot"], week_id, body["poc"] or ""))
    return web.json_response({"ok": True, **result})


async def skip_week(request):
    return web.json_response({"ok": True, **await weekly.skip_week(_week_id(request))})


def _cancel_args(body):
    notify = body.get("notify", True)
    if not isinstance(notify, bool):
        raise AnnouncementError("notify", "notify must be true or false.")
    return body.get("reason"), notify


async def cancel_week(request):
    reason, notify = _cancel_args(await _json(request))
    result = await weekly.cancel_week(request.app["bot"], _week_id(request), _admin(request), reason, notify)
    return web.json_response({"ok": True, **result})


async def restore_week(request):
    return web.json_response({"ok": True, **await weekly.restore_week(_week_id(request))})


async def run_weekly(request):
    """Run the weekly automation now (used right after it's turned on)."""
    made = await weekly.ensure_weeks()
    return web.json_response({"ok": True, "created": len(made)})


async def edit_announcement(request):
    aid = _announcement_id(request)
    await announcement_service.edit_announcement(request.app["bot"], aid, await _json(request))
    return web.json_response({"ok": True})


async def close_announcement(request):
    await announcement_service.close_now(_announcement_id(request))
    return web.json_response({"ok": True})


async def cancel_announcement(request):
    reason, notify = _cancel_args(await _json(request))
    result = await announcement_service.cancel(
        request.app["bot"], _announcement_id(request), _admin(request), reason, notify
    )
    return web.json_response({"ok": True, **result})


async def delete_announcement(request):
    await announcement_service.delete(request.app["bot"], _announcement_id(request))
    return web.json_response({"ok": True})


async def resync(request):
    aid = _announcement_id(request)
    await _reactable(aid)
    text = await resync_sheet(request.app["bot"], aid)
    if not sheet_reply_ok(text):
        return _error(502, "sheet_failed", f"The Google Sheet didn't confirm the resync: {text or 'no reply'}")
    return web.json_response({"ok": True})


# ─────────────────────────────────────────────────────────────
# Signup entries
# ─────────────────────────────────────────────────────────────
async def add_entry(request):
    bot = request.app["bot"]
    aid = _announcement_id(request)
    ann = await _reactable(aid)
    if ann["cancelled_at"]:
        raise SignupError("cancelled", "This ride was cancelled, so nobody can be added to it.", 409)
    body = await _json(request)

    user_id = _user_id(body.get("user_id"))
    member = await _member(bot, user_id)
    if member is None:
        raise SignupError("not_in_server", "That person isn't in the Discord server.", 400)
    if await signups.get_entry(aid, user_id):
        raise SignupError("already_registered", "Already signed up for this announcement. Edit them instead.", 409)

    role = body.get("role")
    if role not in ("driver", "rider"):
        raise SignupError("role", "Role must be driver or rider.")
    school = signups.parse_school(body.get("school") or get_school(member))
    # Seats and phone can be left blank for anyone an admin adds by hand
    phone = signups.parse_phone(body.get("phone"), optional=True)
    info = signups.parse_info(body.get("info"))
    after_service = signups.parse_after_service(body.get("after_service"), ann["content_category"])

    # Admin-entered details aren't saved as the person's defaults (save_info=False)
    if role == "driver":
        seats = signups.parse_seats(body.get("seats"), optional=True)
        result = await signups.register_driver(
            bot, aid, member, school, seats, phone, info, after_service, save_info=False
        )
    elif role == "rider":
        result = await signups.register_rider(
            bot, aid, member, school, phone, info, after_service, save_info=False
        )
    else:
        raise SignupError("role", "Role must be driver or rider.")

    await refresh_dashboard_for_announcement(bot, aid)
    return web.json_response({"ok": True, **result}, status=201)


async def edit_entry(request):
    bot = request.app["bot"]
    aid = _announcement_id(request)
    user_id = _user_id(request.match_info["user_id"])
    member = await _member_or_name(bot, user_id)

    result = await signups.update_entry(bot, aid, member, await _json(request))
    await refresh_dashboard_for_announcement(bot, aid)
    return web.json_response({"ok": True, "sheet_synced": result["sheet_synced"]})


async def remove_entry(request):
    """Same as the person pressing Withdraw, including leaving the schedule."""
    bot = request.app["bot"]
    aid = _announcement_id(request)
    await _reactable(aid)
    user_id = _user_id(request.match_info["user_id"])
    member = await _member_or_name(bot, user_id)

    result = await signups.withdraw(bot, aid, user_id, member)
    if result is None:
        raise SignupError("not_registered", "That person isn't signed up for this announcement.", 404)

    await refresh_dashboard_for_announcement(bot, aid)
    await signups.post_withdraw_notice(
        bot, member.display_name, result["entry"], result["content_category"], removed_by=_admin(request)
    )
    return web.json_response({
        "ok": True,
        "same_day": result["same_day"],
        "sheet_synced": result["sheet_synced"],
    })


# ─────────────────────────────────────────────────────────────
# Driver availability (reads go straight to Postgres from the website)
# ─────────────────────────────────────────────────────────────
def _poll_id(request) -> uuid.UUID:
    try:
        return uuid.UUID(request.match_info["poll_id"])
    except ValueError:
        raise AvailabilityError("That availability month doesn't exist.", "not_found", 404)


async def open_availability(request):
    body = await _json(request)
    result = await availability.admin_open_month(
        request.app["bot"], str(body.get("month", "")).strip(),
        str(body.get("exclude") or ""), str(body.get("sunday_host") or ""),
    )
    return web.json_response({"ok": True, "poll_id": str(result["poll_id"]),
                              "missing_channels": result["missing_channels"]}, status=201)


async def close_availability(request):
    return web.json_response({"ok": True, **await availability.admin_close(
        request.app["bot"], _poll_id(request))})


async def set_availability_entries(request):
    body = await _json(request)
    picks = body.get("picks")
    if not isinstance(picks, list) or not all(isinstance(p, dict) for p in picks):
        raise AvailabilityError("picks must be a list of {ride_date, ride_type}.")
    result = await availability.admin_set_entries(
        request.app["bot"], _poll_id(request), _user_id(request.match_info["user_id"]),
        body.get("school"), picks,
    )
    return web.json_response({"ok": True, **result})


async def add_assignment(request):
    body = await _json(request)
    result = await availability.admin_assign(
        request.app["bot"], _poll_id(request), _user_id(body.get("user_id")),
        body.get("ride_date"), body.get("ride_type"), body.get("school"), _admin(request),
    )
    return web.json_response({"ok": True, **result}, status=201)


async def remove_assignment(request):
    q = request.query
    result = await availability.admin_unassign(
        request.app["bot"], _poll_id(request), _user_id(request.match_info["user_id"]),
        q.get("ride_date"), q.get("ride_type"),
    )
    return web.json_response({"ok": True, **result})


# ─────────────────────────────────────────────────────────────
# Server
# ─────────────────────────────────────────────────────────────
def build_app(bot) -> web.Application:
    app = web.Application(middlewares=[_middleware])
    app["bot"] = bot
    app.add_routes([
        web.get("/health", health),
        web.post("/announcements", create_announcement),
        web.post("/announcements/series", create_series),
        web.patch("/announcements/{announcement_id}", edit_announcement),
        web.delete("/announcements/{announcement_id}", delete_announcement),
        web.post("/announcements/{announcement_id}/close", close_announcement),
        web.post("/announcements/{announcement_id}/cancel", cancel_announcement),
        web.post("/announcements/{announcement_id}/resync-sheet", resync),
        web.post("/announcements/{announcement_id}/entries", add_entry),
        web.patch("/weeks/{week_id}", edit_week),
        web.post("/weeks/{week_id}/skip", skip_week),
        web.post("/weeks/{week_id}/cancel", cancel_week),
        web.post("/weeks/{week_id}/restore", restore_week),
        web.post("/weekly/run", run_weekly),
        web.patch("/announcements/{announcement_id}/entries/{user_id}", edit_entry),
        web.delete("/announcements/{announcement_id}/entries/{user_id}", remove_entry),
        web.post("/availability", open_availability),
        web.post("/availability/{poll_id}/close", close_availability),
        web.put("/availability/{poll_id}/entries/{user_id}", set_availability_entries),
        web.post("/availability/{poll_id}/assignments", add_assignment),
        web.delete("/availability/{poll_id}/assignments/{user_id}", remove_assignment),
    ])
    return app


async def start(bot):
    """Start the API once. Skipped (with a log line) when BOT_API_SECRET isn't set."""
    global _runner
    if _runner is not None:
        return
    if not API_SECRET:
        print("[bot_api] BOT_API_SECRET not set; admin API disabled")
        return
    runner = web.AppRunner(build_app(bot), access_log=None)
    await runner.setup()
    # Listen on IPv4 and IPv6: Railway's private network may use either.
    # (asyncio makes a "::" socket IPv6-only, so both are listed.)
    site = web.TCPSite(runner, host=["0.0.0.0", "::"], port=API_PORT)
    try:
        await site.start()
    except OSError as e:
        print(f"[bot_api] couldn't listen on port {API_PORT}: {e}")
        await runner.cleanup()
        return
    _runner = runner
    print(f"[bot_api] listening on port {API_PORT}")
