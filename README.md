# 🚗 Journey Rides Discord Bot

A Discord bot for managing **scheduled ride announcements**, **driver/rider signups**, and **live admin dashboards** with automatic closing and exporting.

Built with `discord.py` (v2), **PostgreSQL**, **Google Apps Script**, and persistent UI views.

---

## ✨ Features

- 📢 Scheduled announcements with automatic posting
- ⏳ Auto-close announcements at a specified time
- 🚘 Driver & rider signup system
- 📊 Live admin dashboard with pagination
- 🔄 Automatic Google Sheet Syncing
- 📤 Exportable signup snapshots (Google Sheets–ready)
- 🔁 Persistent buttons and views across restarts
- 🗑 Automatic cleanup of old announcements

---

## 🛠 Requirements

- **Python 3.10+**
- **Docker** (for local PostgreSQL)
- A Discord bot with:
  - Message Content Intent
  - Server Members Intent
- A Discord server with:
  - Public announcement channel
  - Admin dashboard channel
  - School role IDs (GT / Emory / GSU)
- A Google Sheet with:
  - Google Apps Script (set to available to anyone)

---

## 🐘 Local PostgreSQL Setup (Docker)

This project uses **PostgreSQL** for both local development and production.
To ensure parity between environments, Postgres should be run locally using Docker.
**Everytime you start the bot, ensure that Postgres is running on Docker.**

---

### 1️⃣ Install Docker

If Docker is not already installed:

- macOS / Windows: https://www.docker.com/products/docker-desktop
- Linux: https://docs.docker.com/engine/install/

Verify installation:

```bash
docker --version
```

### 2️⃣ Start PostgreSQL Container

Run the following command to start a local Postgres instance:

```bash
docker run --name journey-postgres \
  -e POSTGRES_USER=journey \
  -e POSTGRES_PASSWORD=journey \
  -e POSTGRES_DB=journey \
  -p 5432:5432 \
  -d postgres:16
```

This will:

- Create a database named journey
- Expose Postgres on localhost:5432
- Persist data as long as the container exists

### 3️⃣ Stopping / Restarting PostgreSQL

Stop the database:

```bash
docker stop journey-postgres
```

Restart it later:

```bash
docker start journey-postgres
```

Remove it entirely (⚠️ deletes all data):

```bash
docker rm -f journey-postgres
```

## 💻 Discord Bot Setup (Discord Developer Profile)

This project uses **Discord Developer Profile** to set up the Discord bot, configure its permissions, and connect it to production.

---

### 1️⃣ Login to Discord Developer Profile

1. Go to the Discord Developer Portal:  
   https://discord.com/developers/applications
2. Log in with the Discord account that will own the bot.
3. Click **New Application**, give it a name, and create it.

---

### 2️⃣ Create the Bot User

1. In the application dashboard, select **Bot** from the left sidebar.
2. Click **Add Bot** and confirm.
3. (Optional but recommended)
   - Set a bot username
   - Upload a bot avatar
4. Enable only the **Privileged Gateway Intents** your bot actually needs.

---

### 3️⃣ Copy the Bot Token

1. In the **Bot** tab, locate **Bot Token**.
2. Click **Reset Token** or **Copy**.
3. Store the token securely.

⚠️ **Do not commit this token to version control or share it publicly.**

Add it to your `.env` file:

    DISCORD_TOKEN=your_bot_token_here

---

### 4️⃣ Configure Bot Permissions

The bot requires the following permissions:

- Manage Messages  
- Send Messages  
- Use External Emojis  
- Add Reactions  
- Embed Links  

To configure permissions:

1. Go to **OAuth2 → URL Generator**
2. Under **Scopes**, select:
   - bot
3. Under **Bot Permissions**, enable:
   - Manage Messages
   - Send Messages
   - Use External Emojis
   - Add Reactions
   - Embed Links

An invite URL will be generated automatically.

---

### 5️⃣ Invite the Bot to a Server

1. Copy the generated OAuth2 invite URL.
2. Open it in your browser.
3. Select the server to invite the bot to.
4. Click **Authorize**.
5. Complete the CAPTCHA.

The bot will now appear in the server (offline until running).

---



### 🔐 Security Notes

- Never expose your bot token
- Reset the token immediately if compromised
- Use environment variables for all secrets
- Grant only the permissions the bot actually needs

## 📊 Google Sheets Setup (Apps Script Web App)

This project uses a **Google Apps Script Web App** to automatically export the rides data into a Google Sheet. Contact **Joshua Yi** (@jshuao on Discord) if there are any issues with the Google Apps Script on deployment.

---

### 1️⃣ Prep the Google Sheet

1. Go to Google Sheets and create a new spreadsheet (or open existing one).
2. Look at the tabs at the bottom left of the screen. 
3. You **must** create or rename three tabs to match these exactly (capitalization and spaces matter!):
   - `Friday PM Imports`
   - `Sunday Service Imports`
   - `Special Event Imports`
4. Do **NOT** add column headers to the sheet.

Each school (GT, Emory, GSU, left to right) gets its own block of columns:

| Tab | Columns per school |
|-----|--------------------|
| `Friday PM Imports`, `Special Event Imports` (8) | Driver name, seats, phone, info · Rider name, phone, info · *(blank)* |
| `Sunday Service Imports` (10) | Driver name, seats, phone, info, **F/R** · Rider name, phone, info, **F/R** · *(blank)* |

**F/R** is the Sunday Service signup question "F = Food, R = Return to campus, N = No preference".

---

### 2️⃣ Add the Apps Script Code

1. On your Google Sheet, click **Extensions → Apps Script** in the top menu bar.
2. A new code editor tab will open, likely showing a file named `Code.gs`.
3. Delete all the default code inside (the empty `myFunction` block).
4. Paste the complete **Journey Rides Apps Script** (the Javascript code provided for this project) into the editor.
   - Found in `googleappscript.js`
5. Click the **Save** icon (the floppy disk) at the top.

---

### 3️⃣ Deploy the Web App (Crucial Step)

This is where we turn the code into a live URL that your Discord bot can talk to.

1. In the top right corner of the Apps Script editor, click the big blue **Deploy** button.
2. Select **New deployment**.
3. Next to "Select type", click the gear icon ⚙️ and choose **Web app**.
4. Configure the settings exactly like this:
   - **Description:** Journey Rides Bot
   - **Execute as:** `Me (your.email@gmail.com)`
   - **Who has access:** `Anyone` *(⚠️ **CRITICAL:** If you set this to anything else, the bot will be blocked!)*
5. Click **Deploy**.

---

### 4️⃣ Authorize the Script

Because you wrote a custom script asking to edit your spreadsheets, Google will ask you to verify it.

1. Click **Authorize access** on the popup.
2. Select the Google account that owns the spreadsheet.
3. You will see a warning screen saying "Google hasn’t verified this app."
4. Click the small **Advanced** text at the bottom.
5. Click **Go to Untitled project (unsafe)**.
6. Click **Allow** to grant the script permission to edit your sheets.

---

### 5️⃣ Connect to the Bot

1. Once authorized, a "Deployment successfully updated" window will appear.
2. Under the "Web app" section, copy the **URL** (it will end in `/exec`).
3. Store this URL securely. 

Add it to your `.env` file just like your Discord token:

    GOOGLE_URL=https://script.google.com/macros/s/your_long_script_id_here/exec

---

### 6️⃣ (OPTIONAL) Sync to public spreadsheet

1. Open the public spreadsheet and go to the import pages.
2. Click the top-left cell where you want the data to be imported to and type:
   ```=IMPORTRANGE("PRIVATE_SHEET_URL", "SHEET_NAME_FROM_PRIVATE_URL!A1:AD100")```
   Do this for each page, Friday PM Imports (Private) -> Friday PM Import (Public), Sunday Service Imports (Private) -> Sunday Service Import (Public), and Special Event Imports (Private) -> a public Special Event tab if you want one.

### 🔐 Security Notes

- **Never share your Web App URL publicly.** Anyone with this link can send HTTP POST requests to add or delete rows in your spreadsheet.
- Do not delete the Google Account that created the script, or the Web App will go offline.
- If you ever need to update the Javascript code in the future, you **must** deploy it as a New Version (Deploy → Manage Deployments → Edit ✏️ → New version → Deploy).

## 🚀 Getting Started

### 1️⃣ Clone the Repository

```bash
git clone <your-repo-url>
cd journey-rides
``` 

### 2️⃣ Create a Virtual Environment
```bash
python3 -m venv venv
source venv/bin/activate
```

### 3️⃣ Install Dependencies
```bash
pip install -r requirements.txt
```

### 4️⃣ Configure Environment Variables

Create a .env file in the project root (real values are shared privately):

```bash
DISCORD_TOKEN=your_bot_token_here

DATABASE_URL=postgresql://journey:journey@localhost:5432/journey

SERVER_ID=123456789012345678
PUBLIC_CHANNEL_ID=123456789012345678
ADMIN_CHANNEL_ID=123456789012345678
WITHDRAW_CHANNEL_ID=123456789012345678
AVAILABILITY_CHANNEL_ID_GT=123456789012345678      # GT drivers' availability channel
AVAILABILITY_CHANNEL_ID_EMORY=123456789012345678   # Emory drivers' availability channel

ALLOWED_ROLE_ID=123456789012345678
GT_ROLE_ID=123456789012345678
EMORY_ROLE_ID=123456789012345678
GSU_ROLE_ID=123456789012345678

# Optional: internal API for the admin website (journey-rides-web).
# Leave BOT_API_SECRET unset to keep the API off.
BOT_API_SECRET=a-long-random-string
BOT_API_PORT=8080
```

### 5️⃣ Run the Bot

```bash
python bot.py
```

On first startup:

- A PostgreSQL connection pool is created

- Database tables are initialized automatically from schema.sql

You should see:

```bash
[scheduler] started
```

Your slash commands will sync automatically.

## 🧭 Slash Commands Overview

| Command | Description | Example |
|--------|-------------|---------|
| /announcement_create | Schedule a new announcement (refer to parameter definitions below for more information). Optional `ride_date` links it to the availability schedule so assigned drivers are auto-registered on send. | title:**Sunday Service Rides for 1/11/2026**<br>send_at:**2026-01-04 08:00**<br>end_at:**2026-01-10 23:00**<br>reactable:**True**<br>ride_date:**2026-01-11** (optional) |
| /announcement_edit | Edit a sent or closed announcement | announcement_id:**550e8400-e29b-41d4-a716-446655440000** |
| /announcement_delete | Permanently delete an announcement | announcement_id:**550e8400-e29b-41d4-a716-446655440000** |
| /announcement_unschedule | Remove a scheduled announcement | announcement_id:**550e8400-e29b-41d4-a716-446655440000** |
| /announcement_view | View all announcements and content | (no arguments) |
| /availability_create | Open a monthly driver-availability poll; posts a **Set my availability** form button into each school's availability channel, covering every Friday PM / Sunday Service date that month, plus the live admin message in the admin channel. Drivers are then added to rides automatically as riders sign up — see below. **A month can only be sent once.** | month:**2026-09**<br>exclude:**2026-09-25** (optional)<br>sunday_host:**2026-09-06J, 2026-09-13G** (optional) |


## 🗓 Monthly Driver Availability

Plan a month of driving ahead of time:

1. `/availability_create month:2026-09` (or **Open a month** on the admin website) posts a message into **each school's own channel** — `AVAILABILITY_CHANNEL_ID_GT` and `AVAILABILITY_CHANNEL_ID_EMORY` (both required). **🗓 Set my availability** opens a checkbox form: one list of Fridays, one of Sundays, pre-ticked with the driver's current answer, plus **Repeat in future months** (*Every Friday* / *Every Sunday*). Repeating days are stored in `driver_recurring` and pre-tick next month's form until the driver unticks them. Saving again replaces the previous answer; a driver in the wrong school's channel is turned away. **📋 My schedule** shows the rides they're driving, their availability and their repeating days; **🗑 Clear** wipes their availability. Messages posted with the old dropdown are swapped to the new buttons automatically at startup. A month can only be created once — the poll row is kept permanently. *(GSU does not currently use the monthly availability system — only GT and Emory.)*

   **`sunday_host`** (optional) sets which campus each Sunday service is at, so each school's dropdown only shows the Sundays *its* drivers are needed for. Format: comma-separated `YYYY-MM-DD` + a letter — **`J`** joint service (both schools drive), **`E`** Emory-hosted service (**GT** drives — GT students need rides to Emory), **`G`** GT-hosted service (**Emory** drives). If you use it, list **every** Sunday that month (e.g. `2026-09-06J, 2026-09-13G, 2026-09-20G, 2026-09-27E`). Friday PM dates always go to both schools. Omit `sunday_host` entirely and every date goes to both, as before.
2. A single **live admin message** is posted to the admin channel for the month, with a row of admin buttons underneath (only members with **Manage Messages** can use them). Until anyone is driving it shows the availability list: per school, a "by ride" list (who's available each date) and a "by driver" list (each driver → their dates). It edits itself in place each time a driver responds (and is re-posted if someone deletes it).
3. **There is no Assign step.** Nobody is put on a ride until its signup post is out. While signups are open, every rider signup (and every driver withdrawal or seat change) makes the bot check each school on that post: if riders outnumber seats, it adds drivers who marked that date available, picking whoever has driven least this month, until the seats cover the riders. Drivers with no seat count on file count as `DEFAULT_SEATS` (4). Each added driver is signed up on the post, gets a DM, and the admin channel gets a note. Once anyone is driving, the live admin message shows the per-school driving schedule.
4. **📋 Availability** shows the availability list privately — handy once the admin message has switched to the schedule.
5. **🔒 Close poll** (asks for confirmation) locks the drivers' form. Drivers who already marked a date can still be added as riders sign up.

If a driver marks a date **while that ride's signups are already open and short on seats**, they're added straight away and told so in the form's reply.

Admins can also put a driver on a ride (or take them off) by hand on the website; hand-placed drivers are signed up when the post goes out, or straight away if it already has.

Views persist across restarts. One poll per month, ever (enforced by a unique index on `availability_polls.month`).

### Pipeline into weekly announcements

When you create an announcement with a `ride_date` (and `reactable: True`), the drivers assigned to
that `(ride_date, category)` in the availability schedule are **auto-registered as drivers** — they
don't need to press *I'm a Driver*. Extra drivers can still sign up normally, and any driver can still
*Withdraw*.

An already-registered driver (assigned or self-signed-up) can press *I'm a Driver* again at any time
to **update their seats, phone, and notes** (and, for Sunday Service, their F/R answer) — the modal is pre-filled with their current values and
their spot on the list / sheet stays put. Only riders are asked to withdraw first.

`ride_date` must land on a **Friday** (Friday PM) or a **Sunday** (Sunday Service), and its weekday
must match the ride category entered in the announcement modal — otherwise the create fails and you
re-run `/announcement_create`.

The announcement's driver list is reconciled with the schedule whenever:

1. when the announcement sends,
2. when riders outnumber seats and more drivers are pulled in, and
3. when an admin places or removes a driver on the website.

Each reconcile **adds** assigned drivers who aren't signed up and **withdraws** drivers who were
auto-added but are no longer assigned. Manually-signed-up drivers are never touched. The admin
dashboard and Google Sheet are updated to match, and an admin-channel note summarises the changes.

- Assigned drivers are always registered. If a driver has saved seats + phone (from a previous
  signup, in `saved_info`) those are filled in; otherwise they're registered with blank seats/phone
  and the admin note flags them to press *I'm a Driver* to fill it in.
- Drivers assigned but no longer in the server are skipped and listed in the admin note.
- Already-**closed** announcements are left alone.

**Shortfall alert on close.** When a `ride_date` announcement's signups close, each school (GT /
Emory) whose total driver **seats < riders** gets an urgent "drivers needed" post in its availability
channel, showing the seat/rider counts and the shortfall. Schools that are covered get nothing.


## 📢 Creating Announcements

| Parameter | Description |
|-----------|-------------|
| title | Title of the announcement shown in embeds and dashboards |
| send_at | When the announcement is sent. Format: YYYY-MM-DD HH:MM (US/Eastern) |
| end_at | When requests close. Must be same as or after send_at (US/Eastern). If the announcement is non-reactable, just enter some arbitrary time in the future.|
| reactable | Whether users can submit ride requests and driver entries. If True, users will be able to submit ride requests and driver entries. If False, the announcement will have no buttons for submitting requests, and no admin dashboard will be displayed. In other words, it will be a simple announcement that could be used as reminders to sign up etc. |
| Category *(modal)* | Asked in the pop-up modal when `reactable` is True. **F** = Friday PM, **S** = Sunday Service — these sync live to the Google Sheet (`Friday PM Imports` / `Sunday Service Imports`). **E** = Special Event — use it for one-off events that don't belong in the recurring Friday/Sunday sheets. It syncs live to its own tab, `Special Event Imports`, exactly like F/S: the tab is wiped when the announcement sends, and only the **most recently sent** Special Event syncs — if two overlap, sign-ups for the older one stop reaching the sheet (use the dashboard's **📊 Export Snapshot** for it). Special Events can't have a `ride_date`, so the driver pipeline and same-day "WITHDRAWN" marking don't apply. |
| ride_date | *(optional)* The calendar date of this ride, `YYYY-MM-DD`. Must be a Friday or Sunday and match the ride category (**F/S only** — Special Events can't have a `ride_date`). If set and `reactable` is True, drivers assigned to that date in the monthly availability schedule are auto-registered (and kept in sync). Leave blank to disable the pipeline. |

---

## 📂 File Structure & Responsibilities

### `bot.py`
**Main entry point**
- Bot startup
- Command registration
- Persistent view restoration
- Scheduler loop initialization

---

### `views.py`
**User-facing UI logic**
- Modals for announcements & drivers
- Ride request / driver / withdraw buttons
- Public interaction handling

---

### `scheduler.py`
**Background automation**
- Sends scheduled announcements
- Closes expired announcements
- Deletes old announcements (180 days)
- Keeps dashboards in sync

> Run only **one** bot process against a database. Two live instances double-send announcements and
> cause `10062 Unknown interaction` errors on slash commands.

---

### `dashboard.py`
**Admin dashboard rendering**
- Builds multi-page embeds
- Aggregates drivers/riders by school
- Refreshes dashboards on changes

---

### `availability.py`
**Monthly driver availability & assignment**
- Poll / occurrence / entry / assignment DB helpers
- Renders the availability list and the driving-schedule embeds
- `refresh_admin_message` — the one live admin message per poll (availability first, the schedule once assigned), with the `AdminPanelView` buttons (Availability / Close → `run_close`)
- `AvailabilityView` / `AvailabilityModal` — persistent per-school "Set my availability" button that opens the checkbox form (plus "My schedule" / "Clear"; school-scoped; disabled when the poll closes), re-registered on startup by `restore_views`
- `topup_for_riders` — adds available drivers to an open ride whenever riders outnumber seats; `topup_open_rides` — the same check right after a driver adds availability
- `open_month` and `admin_*` — shared by the slash command and the admin website (`bot_api.py` `/availability/...`)
- `AvailabilityCommands` — the `/availability_create` slash command (a cog added in `bot.py`)
- `prefill_announcement_drivers` / `sync_assignments_to_announcements` — reconcile a sent announcement's driver signups with the current assignments (add + auto-withdraw)
- `request_drivers_if_short` — per-school "drivers needed" call-out, posted **only** when an announcement closes with driver seats < riders

---

### `dashboard_paginator.py`
**Dashboard controls**
- Prev / Next page navigation
- Snapshot export button
- Persistent pagination state

---

### `exporter.py`
**Export logic**
- Automatically syncs signup data into the targeted Google Sheet
- Converts signup data into a paste-ready tab-separated format
- Designed for Google Sheets templates

---

### `db.py`
**Async SQLite helpers**
- Query execution
- Fetch helpers
- Database initialization

---

### `time_utils.py`
**Time handling utilities**
- Eastern ↔ UTC conversions
- Discord relative timestamps
- Announcement close formatting

---

### `schema.sql`
**Database schema**
- `announcements`
- `ride_entries`
- `saved_info`
- `availability_polls`, `availability_poll_messages`, `availability_occurrences`, `availability_entries`, `availability_assignments`

---

## 🔐 Permissions Required

The bot requires the following Discord permissions:
- **Manage Messages** (for admin commands)
- **Read Message History**
- **Send Messages**
- **Use Slash Commands**

---

## 🧠 Notes

- **Important**: All times must be entered with the following format: YYYY-MM-DD TT:TT (e.g. 2026-01-10 09:00). Entered times are assumed to be Eastern Time, but is converted to UTC internally (check time_utils.py)
- **Important**: Admin dashboard pagination has global impact. In other words, if an admin clicks the next button on the dashboard, other admins will have their dashboards also panel to the next page.
- Buttons and dashboards persist across bot restarts
- Dashboards auto-refresh every second
- Editing closed announcements is allowed
- Riders and drivers cannot double-register


## 🌐 Admin Website API

The admin website ([journey-rides-web](https://github.com/jshuao/journey-rides-web)) manages announcements, signup rosters, rider–driver pairings and shortfalls. It reads this bot's Postgres directly and sends every action with Discord or Google Sheet side effects to a small internal HTTP API in the bot (`bot_api.py`).

- Starts on launch when `BOT_API_SECRET` is set. It listens on `BOT_API_PORT` (default 8080) on IPv4 and IPv6.
- On Railway, keep the bot private (no public domain). The website reaches it at `http://${{bot.RAILWAY_PRIVATE_DOMAIN}}:8080` with the same `BOT_API_SECRET`.
- Every request needs `Authorization: Bearer <BOT_API_SECRET>`. The website names the admin in `X-Admin-User`.
- The endpoints run the same code as the buttons and slash commands (`signups.py`, `announcement_service.py`). Removing someone from the website is the same as them pressing **Withdraw**: the dashboard, the Sheet and the withdraw channel are updated, and they're taken off the availability schedule for that ride.

| Method | Path | Does |
| --- | --- | --- |
| GET | `/health` | `{ok, discord_ready}` |
| POST | `/announcements` | Schedule an announcement. Times without an offset are US/Eastern. |
| POST | `/announcements/series` | The 3-announcement service series (`/announcement_service`) |
| PATCH | `/announcements/{id}` | Edit. Scheduled: anything. Open: text, category, close time. Closed: text, category. |
| POST | `/announcements/{id}/close` | Close signups now |
| POST | `/announcements/{id}/cancel` | Cancel a ride `{reason?, notify?}`: unscheduled if not posted; otherwise the post is marked cancelled, its buttons removed, and everyone signed up is DM'd |
| DELETE | `/announcements/{id}` | Unschedule, or delete with its post, dashboard and signups |
| POST | `/announcements/{id}/resync-sheet` | Rebuild the Sheet tab from the database |
| POST | `/announcements/{id}/entries` | Add a driver or rider by hand |
| PATCH | `/announcements/{id}/entries/{user_id}` | Edit school, seats, phone, info, after-service |
| DELETE | `/announcements/{id}/entries/{user_id}` | Remove (same as Withdraw) |
| PATCH | `/weeks/{week_id}` | Weekly series: set the on-site POC (`poc`) or switch Joint/College (`type`, only before anything has posted) |
| POST | `/weeks/{week_id}/skip` | Cancel a week's posts that haven't gone out; the automation won't recreate it |
| POST | `/weeks/{week_id}/cancel` | Cancel the week's ride at any stage (skip + cancel anything already posted) |
| POST | `/weeks/{week_id}/restore` | Bring a skipped week back |
| POST | `/availability` | Open a month (`month`, optional `exclude`, `sunday_host`) |
| POST | `/availability/{poll_id}/close` | Close the month |
| PUT | `/availability/{poll_id}/entries/{user_id}` | Set a driver's availability for them (`school`, `picks`) |
| POST | `/availability/{poll_id}/assignments` | Put a driver on a ride by hand |
| DELETE | `/availability/{poll_id}/assignments/{user_id}?ride_date=&ride_type=` | Take a driver off a ride |
| POST | `/weekly/run` | Run the weekly automation now |

### Weekly series

Friday PM, Sunday Service and Special Events (Upper Room, on Saturdays: `UR`) can post their 3-announcement series every week on their own. Upper Room posts are Special Event (`E`) announcements, so they use the E sheet tab and stay out of the driver availability system. Each section is **off** until it's turned on from the website. When it's on, the scheduler creates each week's series (from the section's default template; Sunday defaults to College) about a week before the signup post goes out, with the on-site POC as `TBD` until an admin fills it in. Templates start as copies of `service_templates.py` in the `service_templates` table and can be edited from the website; `{date}` and `{poc}` are filled in per week. Each week is a row in `service_weeks` (also made by `/announcement_service`, so the automation never doubles up). A skipped week keeps its row.

The bot also keeps two tables for the website: `members` (names and schools, refreshed on startup and from member events) and `ride_pairings` (written only by the website; never shown in Discord or the Sheet).
