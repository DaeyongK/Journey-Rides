import os
import discord
from db import execute, fetchone
from time_utils import (
    ride_type_for_date,
    ride_type_label,
    ANNOUNCEMENT_CATEGORIES,
    asks_after_service,
)
from dashboard import refresh_dashboard_for_announcement
import signups
from signups import SignupError
import announcement_service
from dotenv import load_dotenv
load_dotenv()

# ─────────────────────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────────────────────
ADMIN_CHANNEL_ID = int(os.getenv("ADMIN_CHANNEL_ID"))
PUBLIC_CHANNEL_ID = int(os.getenv("PUBLIC_CHANNEL_ID"))
ROLE_IDS = {
    "GT": int(os.getenv("GT_ROLE_ID")),
    "Emory": int(os.getenv("EMORY_ROLE_ID")),
    "GSU": int(os.getenv("GSU_ROLE_ID"))
}

# ─────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────
def get_school(member) -> str:
    for school, role_id in ROLE_IDS.items():
        if any(r.id == role_id for r in member.roles):
            return school
    return None

AFTER_SERVICE_CHOICES = {"F": "Food", "R": "Return to campus", "N": "No preference"}


def add_choice_dropdown(modal, text, choices, default=None, placeholder=None) -> discord.ui.Select:
    # Adds a required single-choice dropdown (wrapped in a Label) to a modal.
    # `choices` maps stored value -> display label. Read the pick via select.values[0].
    select = discord.ui.Select(
        placeholder=placeholder,
        min_values=1,
        max_values=1,
        required=True,
        options=[
            discord.SelectOption(label=label, value=value, default=(value == default))
            for value, label in choices.items()
        ],
    )
    modal.add_item(discord.ui.Label(text=text, component=select))
    return select


def add_after_service_dropdown(modal, default=None) -> discord.ui.Select:
    # Sunday Service only: is this person going to food or back to campus after service?
    return add_choice_dropdown(
        modal, "After service", AFTER_SERVICE_CHOICES, default,
        placeholder="Food, return to campus, or no preference",
    )


def add_category_dropdown(modal, default=None) -> discord.ui.Select:
    return add_choice_dropdown(
        modal, "Category",
        {c: ride_type_label(c) for c in ANNOUNCEMENT_CATEGORIES},
        default, placeholder="Choose a ride category",
    )


SHEET_LAG_NOTE = "\n*The shared sheet is a little behind — it will update automatically in a minute or two.*"


async def get_content_category(announcement_id):
    row = await fetchone(
        "SELECT content_category FROM announcements WHERE id=$1 AND reactable=$2",
        (announcement_id, True)
    )
    return row[0] if row else "F"


async def is_registered(announcement_id, user_id) -> bool:
    row = await fetchone(
        """
        SELECT 1
        FROM ride_entries
        WHERE announcement_id=$1 AND user_id=$2
        """,
        (announcement_id, user_id)
    )
    return row is not None

# ─────────────────────────────────────────────────────────────
# Modals
# ─────────────────────────────────────────────────────────────
class AnnouncementContentModal(discord.ui.Modal, title="Announcement Content"):
    content = discord.ui.TextInput(
        label="Announcement Body",
        style=discord.TextStyle.paragraph,
        placeholder="Paste your full announcement here...",
        required=True,
        max_length=4000,
    )

    def __init__(self, interaction, aid, title, send_at_dt, end_at_dt, reactable, ride_date=None):
        super().__init__()
        self.interaction = interaction
        self.aid = aid
        self.title_val = title
        self.send_at = send_at_dt
        self.end_at = end_at_dt
        self.reactable = reactable
        self.ride_date = ride_date

        self.content_category = add_category_dropdown(self) if self.reactable else None

    async def on_submit(self, interaction: discord.Interaction):
        category_value = self.content_category.values[0] if self.content_category else None

        # Special events aren't tied to a Friday/Sunday and don't use the driver pipeline
        if self.ride_date and category_value == "E":
            await interaction.response.send_message(
                "❌ **Special Event announcements can't have a `ride_date`.** The driver "
                "pipeline only applies to Friday PM / Sunday Service rides. Please run "
                "`/announcement_create` again without `ride_date`.",
                ephemeral=True,
            )
            return

        # The ride date must be the same kind of ride as the category entered above
        if self.ride_date and category_value:
            expected = ride_type_for_date(self.ride_date)
            if expected and expected != category_value:
                await interaction.response.send_message(
                    f"❌ **Ride date / category mismatch.** `{self.ride_date}` is a "
                    f"{self.ride_date.strftime('%A')} "
                    f"(**{ride_type_label(expected)}**), but you entered "
                    f"**{ride_type_label(category_value)}**. "
                    "Please run `/announcement_create` again with matching values.",
                    ephemeral=True,
                )
                return

        await execute(
            """
            INSERT INTO announcements (
                id, title, send_at, end_at, content, content_category, reactable, state, ride_date
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, 'scheduled', $8)
            """,
            (
                self.aid,
                self.title_val,
                self.send_at,
                self.end_at,
                self.content.value,
                category_value,
                self.reactable,
                self.ride_date,
            )
        )

        pipeline_note = ""
        if self.reactable and self.ride_date:
            pipeline_note = (
                f"\n🔗 Drivers assigned for **{self.ride_date}** will be "
                "auto-registered when this announcement sends."
            )

        await interaction.response.send_message(
            f"✅ Announcement created: `{self.aid}`{pipeline_note}",
            ephemeral=True
        )


class AnnouncementEditModal(discord.ui.Modal, title="Edit Announcement"):
    title_input = discord.ui.TextInput(
        label="Announcement Title",
        max_length=256,
        required=True,
    )

    content_input = discord.ui.TextInput(
        label="Announcement Body",
        style=discord.TextStyle.paragraph,
        max_length=4000,
        required=True,
    )

    def __init__(self, announcement_id, old_title, old_content, old_content_category):
        super().__init__()
        self.announcement_id = announcement_id
        self.title_input.default = old_title
        self.content_input.default = old_content

        self.content_category = (
            add_category_dropdown(self, old_content_category)
            if old_content_category is not None else None
        )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        new_category = self.content_category.values[0] if self.content_category else None

        await announcement_service.save_edit(
            interaction.client,
            self.announcement_id,
            title=self.title_input.value,
            content=self.content_input.value,
            content_category=new_category,
        )

        await interaction.followup.send(
            "✅ Announcement updated successfully.",
            ephemeral=True
        )


class DriverModal(discord.ui.Modal, title="Driver Info"):
    seats = discord.ui.TextInput(label="Number of seats", required=True)
    phone = discord.ui.TextInput(label="Phone Number (e.g. 9999999999)", required=True)
    info = discord.ui.TextInput(label="Additional Information (Optional)", required=False)

    def __init__(self, announcement_id, default_seats=None, default_number=None, default_info=None,
                 content_category=None, default_after_service=None):
        super().__init__()
        self.announcement_id = announcement_id
        if (default_seats or default_number):
            self.seats.default = default_seats
            self.phone.default = default_number
        if default_info:
            self.info.default = default_info
        self.after_service = None
        if asks_after_service(content_category):
            self.after_service = add_after_service_dropdown(self, default_after_service)

    async def on_submit(self, interaction: discord.Interaction):
        # Instantly send the loading message
        await interaction.response.send_message("⏳ Registering...", ephemeral=True)

        school = get_school(interaction.user).strip()

        try:
            seats = signups.parse_seats(self.seats.value)
            phone = signups.parse_phone(self.phone.value)
            info = signups.parse_info(self.info.value)
            after_service = self.after_service.values[0] if self.after_service else None

            # Upsert: a driver may already have a row if they were auto-registered
            # from the availability schedule — in that case keep their row_num and
            # just fill in the details they're now submitting.
            result = await signups.register_driver(
                interaction.client, self.announcement_id, interaction.user,
                school, seats, phone, info, after_service,
            )
        except SignupError as e:
            await interaction.edit_original_response(content=f"❌ {e.message}")
            return

        lag_note = "" if result["sheet_synced"] else SHEET_LAG_NOTE
        await interaction.edit_original_response(content="✅ You're registered to drive — seats and info saved." + lag_note)

        await refresh_dashboard_for_announcement(interaction.client, self.announcement_id)

class RiderModal(discord.ui.Modal, title = "Rider Info"):
    phone = discord.ui.TextInput(label="Phone Number (e.g. 9999999999)", required=True)
    info = discord.ui.TextInput(label="Additional Information (Optional)", required=False)
    # Have a "save info" button
    def __init__(self, announcement_id, default_number, content_category=None):
        super().__init__()
        self.announcement_id = announcement_id
        if (default_number):
            self.phone.default = default_number
        self.after_service = None
        if asks_after_service(content_category):
            self.after_service = add_after_service_dropdown(self)

    async def on_submit(self, interaction: discord.Interaction):
        # Instantly send the loading message
        await interaction.response.send_message("⏳ Registering...", ephemeral=True)

        school = get_school(interaction.user).strip()

        try:
            phone = signups.parse_phone(self.phone.value)
            info = signups.parse_info(self.info.value)
            after_service = self.after_service.values[0] if self.after_service else None

            result = await signups.register_rider(
                interaction.client, self.announcement_id, interaction.user,
                school, phone, info, after_service,
            )
        except SignupError as e:
            await interaction.edit_original_response(content=f"❌ {e.message}")
            return

        lag_note = "" if result["sheet_synced"] else SHEET_LAG_NOTE
        await interaction.edit_original_response(content="✅ You are now registered as a rider." + lag_note)

        await refresh_dashboard_for_announcement(interaction.client, self.announcement_id)

# ─────────────────────────────────────────────────────────────
# Ride View (Public Buttons)
# ─────────────────────────────────────────────────────────────

class RideView(discord.ui.View):
    def __init__(self, announcement_id, is_closed: bool):
        super().__init__(timeout=None)
        self.announcement_id = announcement_id

        if not is_closed:
            request = discord.ui.Button(
                label="Request Ride",
                style=discord.ButtonStyle.primary,
                custom_id=f"ride:request:{announcement_id}"
            )
            request.callback = self.request_callback
            self.add_item(request)

        driver = discord.ui.Button(
            label="I'm a Driver",
            style=discord.ButtonStyle.success,
            custom_id=f"ride:driver:{announcement_id}"
        )
        driver.callback = self.driver_callback

        withdraw = discord.ui.Button(
            label="Withdraw",
            style=discord.ButtonStyle.danger,
            custom_id=f"ride:withdraw:{announcement_id}"
        )
        withdraw.callback = self.withdraw_callback

        self.add_item(driver)
        self.add_item(withdraw)

    # ──────────────── Callbacks ────────────────

    async def request_callback(self, interaction: discord.Interaction):
        school = get_school(interaction.user)
        if not school:
            await interaction.response.send_message(
                "❌ You must have a school role (GT, Emory, or GSU) to request a ride.",
                ephemeral=True
            )
            return

        reg = await is_registered(self.announcement_id, interaction.user.id)
        if reg:
            await interaction.response.send_message(
                "⚠️ You are already registered. Please withdraw before switching roles.",
                ephemeral=True
            )
            return

        saved = await fetchone(
        """
        SELECT phone
        FROM saved_info
        WHERE user_id=$1
        """,
        (interaction.user.id,)
        )

        default_number = None

        if saved:
            default_number = saved["phone"]

        content_category = await get_content_category(self.announcement_id)

        await interaction.response.send_modal(
            RiderModal(self.announcement_id, default_number, content_category)
        )

    async def driver_callback(self, interaction: discord.Interaction):
        school = get_school(interaction.user)
        if not school:

            await interaction.response.send_message(
                "❌ You must have a school role (GT, Emory, or GSU) to register as a driver.",
                ephemeral=True
            )
            return

        existing = await fetchone(
            """
            SELECT role, seats, phone, info, after_service
            FROM ride_entries
            WHERE announcement_id=$1 AND user_id=$2
            """,
            (self.announcement_id, interaction.user.id)
        )

        # A rider must withdraw before switching. An existing driver — whether
        # they signed up or were assigned from the availability schedule — can
        # re-open this any time to update their seats / phone / notes.
        if existing and existing["role"] != "driver":
            await interaction.response.send_message(
                "⚠️ You're registered as a rider. Please withdraw before registering as a driver.",
                ephemeral=True
            )
            return

        default_seats = None
        default_number = None
        default_info = None
        default_after_service = None

        if existing:  # already a driver on this ride — prefill their current entry
            default_seats = existing["seats"] or None
            default_number = existing["phone"] or None
            default_info = existing["info"] or None
            default_after_service = existing["after_service"]
        else:
            saved = await fetchone(
                "SELECT seats, phone FROM saved_info WHERE user_id=$1",
                (interaction.user.id,)
            )
            if saved:
                default_seats = saved["seats"]
                default_number = saved["phone"]

        content_category = await get_content_category(self.announcement_id)

        await interaction.response.send_modal(
            DriverModal(
                self.announcement_id, default_seats, default_number, default_info,
                content_category, default_after_service,
            )
        )

    async def withdraw_callback(self, interaction: discord.Interaction):
        # Immediate loading state in ephemeral message
        await interaction.response.send_message("⏳ Withdrawing...", ephemeral=True)

        try:
            result = await signups.withdraw(
                interaction.client, self.announcement_id, interaction.user.id, interaction.user
            )

            if result is None:
                await interaction.edit_original_response(content="ℹ️ You are not registered for this announcement.")
                return

            lag_note = "" if result["sheet_synced"] else SHEET_LAG_NOTE

            # Edit ephemeral response to confirm successful withdrawal
            if result["same_day"]:
                await interaction.edit_original_response(content="✅ You have successfully withdrawn. Since the ride is today, your spot on the sheet has been marked **WITHDRAWN**." + lag_note)
            else:
                await interaction.edit_original_response(content="✅ You have successfully withdrawn and been removed from the ride list." + lag_note)
            await refresh_dashboard_for_announcement(interaction.client, self.announcement_id)

            await signups.post_withdraw_notice(
                interaction.client, interaction.user.display_name,
                result["entry"], result["content_category"],
            )

        except Exception as e:
            print(f"Error during withdrawal: {e}")
            await interaction.edit_original_response(content="⚠️ Something went wrong while withdrawing. Please try again.")
