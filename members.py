"""Keeps the `members` table in step with the Discord server so the admin
website can show names and schools (it never talks to Discord itself).

Full refresh on startup, then kept current from member events in bot.py.
"""

import os

from db import execute, executemany
from views import get_school

SERVER_ID = int(os.getenv("SERVER_ID"))

_UPSERT = """
    INSERT INTO members (user_id, display_name, username, school, in_server, updated_at)
    VALUES ($1, $2, $3, $4, TRUE, NOW())
    ON CONFLICT (user_id) DO UPDATE SET
        display_name = EXCLUDED.display_name,
        username     = EXCLUDED.username,
        school       = EXCLUDED.school,
        in_server    = TRUE,
        updated_at   = NOW()
"""


def _row(member):
    return (member.id, member.display_name, member.name, get_school(member))


async def upsert_member(member):
    if member.bot or member.guild.id != SERVER_ID:
        return
    await execute(_UPSERT, _row(member))


async def mark_left(member):
    if member.guild.id != SERVER_ID:
        return
    await execute(
        "UPDATE members SET in_server=FALSE, updated_at=NOW() WHERE user_id=$1",
        (member.id,),
    )


async def refresh_all(bot):
    guild = bot.get_guild(SERVER_ID)
    if guild is None:
        print("[members] server not found; skipping refresh")
        return
    if not guild.chunked:
        await guild.chunk()

    humans = [m for m in guild.members if not m.bot]
    await executemany(_UPSERT, [_row(m) for m in humans])
    await execute(
        "UPDATE members SET in_server=FALSE, updated_at=NOW() WHERE in_server AND NOT (user_id = ANY($1::bigint[]))",
        ([m.id for m in humans],),
    )
    print(f"[members] synced {len(humans)} members")
