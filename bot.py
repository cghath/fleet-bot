"""
Star Citizen Fleet Manager — Discord bot.

Lets server members register the ships they own, search who owns a given
ship, and compare fleets with another member to find ships in common.

Run with:  python bot.py
Requires a .env file (copy .env.example) with DISCORD_TOKEN set.
"""

import asyncio
import os
import logging
import aiohttp

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

import database as db
from ship_import import (
    MAX_FILE_BYTES, MAX_QTY, Entry, ImportProblem, ShipMatcher, already_owned_lines,
    plan_catalog_sync, read_fleet_file,
)
from ships_seed import RENAMED_SHIPS, SHIP_SEED

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = os.getenv("DB_PATH", "fleet.db")
GUILD_ID = os.getenv("GUILD_ID")  # optional: speeds up slash command sync during dev

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("fleet-bot")

intents = discord.Intents.default()
intents.members = True  # needed to resolve member display names reliably

bot = commands.Bot(command_prefix="!", intents=intents)


# ---------------------------------------------------------------------------
# Autocomplete helpers
# ---------------------------------------------------------------------------

async def ship_autocomplete(interaction: discord.Interaction, current: str):
    matches = await db.catalog_search(DB_PATH, current, limit=25)
    return [app_commands.Choice(name=m, value=m) for m in matches]


async def my_ship_autocomplete(interaction: discord.Interaction, current: str):
    """Autocomplete limited to ships the invoking user actually owns (for remove/set)."""
    fleet = await db.fleet_get_user(DB_PATH, interaction.guild_id, interaction.user.id)
    names = [name for name, _qty in fleet if current.lower() in name.lower()]
    return [app_commands.Choice(name=n, value=n) for n in names[:25]]


def fmt_member(guild: discord.Guild, user_id: int) -> str:
    member = guild.get_member(user_id)
    return member.display_name if member else f"<@{user_id}> (left server)"


MAX_EMBED_DESCRIPTION = 4096


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def chunk_lines(lines: list[str], limit: int) -> list[str]:
    """Join lines with newlines into as few strings as possible, each within `limit`."""
    chunks: list[str] = []
    current = ""
    for line in lines:
        line = shorten(line, limit)
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def join_limited(items: list[str], limit: int, sep: str = ", ") -> str:
    """Join items, replacing whatever doesn't fit in `limit` with '…and N more'."""
    full = sep.join(items)
    if len(full) <= limit:
        return full
    budget = limit - len(f"{sep}…and {len(items)} more")
    kept: list[str] = []
    used = 0
    for item in items:
        cost = len(item) + (len(sep) if kept else 0)
        if used + cost > budget:
            break
        kept.append(item)
        used += cost
    return sep.join(kept + [f"…and {len(items) - len(kept)} more"])


async def send_list_embed(
    interaction: discord.Interaction, title: str, lines: list[str],
    color: discord.Color, footer: str,
):
    """Reply with a list embed, continuing in follow-up messages if it's too long for one."""
    chunks = chunk_lines(lines, MAX_EMBED_DESCRIPTION)
    for i, chunk in enumerate(chunks):
        embed = discord.Embed(title=shorten(title, 256), description=chunk, color=color)
        if len(chunks) > 1:
            embed.set_footer(text=f"{footer} • page {i + 1} of {len(chunks)}")
        else:
            embed.set_footer(text=footer)
        if i == 0:
            await interaction.response.send_message(embed=embed)
        else:
            await interaction.followup.send(embed=embed)


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------

@bot.event
async def on_ready():
    await db.init_db(DB_PATH)
    try:
        renamed, moved = await db.apply_renames(DB_PATH, RENAMED_SHIPS)
        if renamed:
            log.info(f"Merged {renamed} old ship name(s) into current ones; {moved} fleet entries moved.")
    except Exception as exc:
        # Nothing was changed, so the bot can carry on with the old names.
        log.exception("Couldn't merge old ship names", exc_info=exc)
    await db.seed_catalog(DB_PATH, SHIP_SEED)

    if GUILD_ID:
        guild = discord.Object(id=int(GUILD_ID))
        bot.tree.copy_global_to(guild=guild)
        synced = await bot.tree.sync(guild=guild)
    else:
        synced = await bot.tree.sync()

    log.info(f"Logged in as {bot.user}. Synced {len(synced)} commands.")


# ---------------------------------------------------------------------------
# Fleet commands
# ---------------------------------------------------------------------------

@bot.tree.command(name="addship", description="Add a ship to your fleet")
@app_commands.describe(ship="Ship name", quantity="How many (default 1)")
@app_commands.autocomplete(ship=ship_autocomplete)
async def addship(interaction: discord.Interaction, ship: str, quantity: app_commands.Range[int, 1, 999] = 1):
    canonical = await db.catalog_resolve(DB_PATH, ship)
    if canonical is None:
        await interaction.response.send_message(
            f"⚠️ I don't recognize **{ship}** as a ship. Pick one from the autocomplete list, "
            f"or ask an admin to add it with `/addshiptype`.",
            ephemeral=True,
        )
        return

    new_qty = await db.fleet_add(DB_PATH, interaction.guild_id, interaction.user.id, canonical, quantity)
    await interaction.response.send_message(
        f"✅ Added **{quantity}x {canonical}**. You now have **{new_qty}x {canonical}**."
    )


# --- Bulk add: /addships -----------------------------------------------------
#
# A pasted list or an uploaded file becomes a list of Entry objects, shown in a
# private preview. Nothing is saved until the member picks Add or Replace.

LIST_BOX_LIMIT = 4000       # Discord's limit for a pop-up text box


def _quote(raw: str) -> str:
    """A member's own text, made safe to show inside a message."""
    return "“" + discord.utils.escape_markdown(shorten(raw, 60)) + "”"


def build_entries(
    catalog: list[str], aliases: dict[str, str], text: str | None, file_data: bytes | None
) -> list[Entry]:
    """Parse and match a list. CPU-bound, so call it through asyncio.to_thread."""
    matcher = ShipMatcher(catalog, aliases)
    pairs = read_fleet_file(file_data, matcher) if file_data is not None else matcher.parse_text(text or "")
    return matcher.build_entries(pairs)


async def show_import_preview(
    interaction: discord.Interaction, text: str | None = None, file_data: bytes | None = None,
):
    """Fill in the (already deferred) private response with a preview of the list."""
    catalog = await db.catalog_all(DB_PATH)
    aliases = await db.alias_all(DB_PATH)
    try:
        entries = await asyncio.to_thread(build_entries, catalog, aliases, text, file_data)
    except ImportProblem as problem:
        await interaction.edit_original_response(
            content=f"⚠️ {problem}\nRun `/addships` to try again.", embed=None, view=None
        )
        return
    owned = dict(await db.fleet_get_user(DB_PATH, interaction.guild_id, interaction.user.id))
    view = ImportPreviewView(interaction, entries, owned)
    await interaction.edit_original_response(content=None, embed=view.preview_embed(), view=view)


class ShipListModal(discord.ui.Modal, title="Add ships to your fleet"):
    ships = discord.ui.TextInput(
        label="Your ships, one per line or comma-separated",
        style=discord.TextStyle.paragraph,
        placeholder="2x Cutlass Black\nCarrack\nVulture x2, connie andromeda",
        max_length=LIST_BOX_LIMIT,
    )

    def __init__(self, prefill: str = "", previous: "ImportPreviewView | None" = None):
        super().__init__()
        self.ships.default = prefill or None
        self.previous = previous

    async def on_submit(self, interaction: discord.Interaction):
        if self.previous is None:
            await interaction.response.defer(ephemeral=True, thinking=True)
        else:
            if self.previous.finished:
                await interaction.response.send_message(
                    "That list was already saved or cancelled. Run `/addships` to start another.",
                    ephemeral=True,
                )
                return
            self.previous.finished = True
            self.previous.stop()
            await interaction.response.defer()
        await show_import_preview(interaction, text=self.ships.value)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await report_import_error(interaction, error)


async def report_import_error(interaction: discord.Interaction, error: Exception):
    log.exception("Ship import error", exc_info=error)
    message = "Something went wrong with that list. Check `/myfleet`, then try again."
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


class ResolveShipSelect(discord.ui.Select):
    """Asks which ship an unclear entry means. Shown for one entry at a time."""

    SKIP = "__skip__"

    def __init__(self, entry: Entry, remaining: int):
        self.entry = entry
        suffix = f" ({remaining} left)" if remaining > 1 else ""
        super().__init__(
            placeholder=shorten(f"Which ship is “{shorten(entry.raw, 60)}”?{suffix}", 150),
            options=[
                *(discord.SelectOption(label=shorten(c, 100), value=c[:100]) for c in entry.candidates),
                discord.SelectOption(label="None of these, skip it", value=self.SKIP),
            ],
            row=0,
        )

    async def callback(self, interaction: discord.Interaction):
        view: ImportPreviewView = self.view
        if self.values[0] != self.SKIP:
            self.entry.ship = next(c for c in self.entry.candidates if c[:100] == self.values[0])
        self.entry.candidates = []
        view.refresh()
        await interaction.response.edit_message(embed=view.preview_embed(), view=view)


class ImportPreviewView(discord.ui.View):
    def __init__(self, interaction: discord.Interaction, entries: list[Entry], owned: dict[str, int]):
        # Discord stops letting us edit a private message after 15 minutes.
        super().__init__(timeout=600)
        self.origin = interaction
        self.entries = entries
        self.owned = owned
        self.finished = False
        self.resolver: ResolveShipSelect | None = None
        self.refresh()

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
        await report_import_error(interaction, error)

    # --- What the list currently means ---

    def totals(self) -> dict[str, int]:
        totals: dict[str, int] = {}
        for e in self.entries:
            if e.ship and e.valid_qty:
                totals[e.ship] = totals.get(e.ship, 0) + e.qty
        return totals

    def over_limit(self) -> list[str]:
        return [name for name, qty in self.totals().items() if qty > MAX_QTY]

    def unclear(self) -> list[Entry]:
        return [e for e in self.entries if e.valid_qty and not e.ship and e.candidates]

    def left_out(self) -> int:
        return sum(1 for e in self.entries if not e.ship or not e.valid_qty)

    def as_text(self) -> str:
        return "\n".join(f"{e.qty}x {e.ship or e.raw}" for e in self.entries)

    # --- Display ---

    def refresh(self):
        if self.resolver:
            self.remove_item(self.resolver)
            self.resolver = None
        unclear = self.unclear()
        if unclear:
            self.resolver = ResolveShipSelect(unclear[0], len(unclear))
            self.add_item(self.resolver)
        savable = bool(self.totals()) and not self.over_limit()
        self.add_button.disabled = not savable
        self.replace_button.disabled = not savable
        self.edit_button.disabled = len(self.as_text()) > LIST_BOX_LIMIT

    def preview_embed(self) -> discord.Embed:
        totals = self.totals()
        written: dict[str, list[str]] = {}
        for e in self.entries:
            if e.ship and e.valid_qty and e.raw.lower() != e.ship.lower():
                written.setdefault(e.ship, []).append(_quote(e.raw))
        matched = [
            f"{qty}x {name}" + (f" ← {shorten(', '.join(written[name]), 150)}" if name in written else "")
            for name, qty in totals.items()
        ]
        unclear = [_quote(e.raw) for e in self.unclear()]
        unknown = [_quote(e.raw) for e in self.entries if e.valid_qty and not e.ship and not e.candidates]
        bad_qty = [f"{e.qty}x {_quote(e.raw)}" for e in self.entries if not e.valid_qty]

        parts = []
        if matched:
            parts.append("✅ **Ready to save**\n" + join_limited(matched, 1400, "\n"))
        already = already_owned_lines(totals, self.owned)
        if already:
            parts.append(
                "✋ **Already in your fleet** (check before you add these again)\n"
                + join_limited(already, 500, "\n")
            )
        if unclear:
            parts.append("❓ **Not sure** (pick from the menu below)\n" + join_limited(unclear, 500))
        if unknown:
            parts.append(
                "⚠️ **Skipped, not in the ship list** (an admin can use `/updatecatalog` or `/addshiptype`)\n"
                + join_limited(unknown, 500)
            )
        if bad_qty:
            parts.append(f"⚠️ **Skipped, quantity must be 1–{MAX_QTY}**\n" + join_limited(bad_qty, 400))
        if self.over_limit():
            parts.append(
                f"⛔ **More than {MAX_QTY} in total.** Edit the list to continue: "
                + join_limited(self.over_limit(), 300)
            )
        embed = discord.Embed(
            title="Check your list", description="\n\n".join(parts), color=discord.Color.blue()
        )
        embed.set_footer(
            text=f"{sum(totals.values())} ship(s), {len(totals)} type(s) • Nothing is saved yet"
        )
        return embed

    # --- Buttons ---

    async def save(self, interaction: discord.Interaction, replace: bool):
        if self.finished:       # double click
            await interaction.response.defer()
            return
        self.finished = True
        self.stop()
        totals = self.totals()
        await db.fleet_save_many(
            DB_PATH, interaction.guild_id, interaction.user.id, totals, replace=replace
        )
        verb = "Your fleet is now" if replace else "Added"
        text = f"✅ {verb} **{sum(totals.values())} ship(s)** across {len(totals)} type(s)."
        if self.left_out():
            text += f" {self.left_out()} entry(s) from your list were skipped."
        text += "\nUse `/myfleet` to see your fleet."
        await interaction.response.edit_message(content=text, embed=None, view=None)

    @discord.ui.button(label="Add to my fleet", style=discord.ButtonStyle.success, row=1)
    async def add_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.save(interaction, replace=False)

    @discord.ui.button(label="Replace my fleet", style=discord.ButtonStyle.danger, row=1)
    async def replace_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        current = await db.fleet_get_user(DB_PATH, interaction.guild_id, interaction.user.id)
        self.owned = dict(current)
        confirm = ConfirmReplaceView(self)
        await interaction.response.edit_message(embed=confirm.build_embed(current), view=confirm)

    @discord.ui.button(label="Edit list", style=discord.ButtonStyle.secondary, row=1)
    async def edit_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ShipListModal(prefill=self.as_text(), previous=self))

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, row=1)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.finished = True
        self.stop()
        await interaction.response.edit_message(
            content="Cancelled. Your fleet wasn't changed.", embed=None, view=None
        )

    async def on_timeout(self):
        if self.finished:
            return
        self.finished = True
        try:
            await self.origin.edit_original_response(
                content="*This list expired and nothing was saved. Run `/addships` to try again.*",
                embed=None, view=None,
            )
        except discord.HTTPException:
            pass


class ConfirmReplaceView(discord.ui.View):
    """Second step for Replace, since it can remove ships."""

    def __init__(self, preview: ImportPreviewView):
        super().__init__(timeout=600)
        self.preview = preview

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
        await report_import_error(interaction, error)

    def build_embed(self, current: list[tuple[str, int]]) -> discord.Embed:
        totals = self.preview.totals()
        removed = [f"{qty}x {name}" for name, qty in current if name not in totals]
        changed = [
            f"{name}: {qty} → {totals[name]}" for name, qty in current
            if name in totals and totals[name] != qty
        ]
        parts = ["Your fleet will match this list exactly. This can't be undone."]
        if removed:
            parts.append(f"🗑️ **Removed ({len(removed)})**\n" + join_limited(removed, 1500, "\n"))
        if changed:
            parts.append(f"✏️ **Quantity changes ({len(changed)})**\n" + join_limited(changed, 1500, "\n"))
        if not removed and not changed:
            parts.append("Nothing you already have will be removed or changed.")
        if self.preview.left_out():
            parts.append(
                f"⚠️ {self.preview.left_out()} entry(s) from your list were skipped and won't be in your fleet."
            )
        embed = discord.Embed(
            title="Replace your whole fleet?", description="\n\n".join(parts), color=discord.Color.red()
        )
        embed.set_footer(text=f"New fleet: {sum(totals.values())} ship(s), {len(totals)} type(s)")
        return embed

    @discord.ui.button(label="Yes, replace it", style=discord.ButtonStyle.danger)
    async def yes_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.preview.save(interaction, replace=True)

    @discord.ui.button(label="Go back", style=discord.ButtonStyle.secondary)
    async def back_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embed=self.preview.preview_embed(), view=self.preview)


@bot.tree.command(name="addships", description="Add many ships at once: paste a list or upload a fleet file")
@app_commands.describe(file="Optional: a JSON, CSV or text file. Leave empty to paste a list instead.")
@app_commands.guild_only()
async def addships(interaction: discord.Interaction, file: discord.Attachment | None = None):
    if file is None:
        await interaction.response.send_modal(ShipListModal())
        return
    if file.size > MAX_FILE_BYTES:
        await interaction.response.send_message(
            "⚠️ That file is too big. The limit is 1 MB.", ephemeral=True
        )
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        data = await file.read()
    except discord.HTTPException as exc:
        log.warning(f"addships: couldn't download attachment: {exc}")
        await interaction.edit_original_response(content="⚠️ I couldn't download that file. Try again.")
        return
    await show_import_preview(interaction, file_data=data)


# --- Interactive multi-select picker for /addshipsmenu ---------------------
#
# Selection is staged — picking from the dropdown shows a preview but does
# nothing to the fleet until ✅ Confirm is clicked. 🔄 Restart clears the
# pending selection. Paginated with ◀ Prev / Next ▶ when results exceed 25.

async def manufacturer_autocomplete(interaction: discord.Interaction, current: str):
    """Suggest manufacturer names for the search field, plus free-text fallback."""
    MANUFACTURERS = [
        "Aegis Dynamics", "Anvil Aerospace", "Aopoa", "Argo Astronautics",
        "Banu", "Consolidated Outland", "Crusader Industries", "Drake Interplanetary",
        "Esperia", "Gatac", "Greycat Industrial", "Kruger Intergalactic",
        "MISC", "Mirai", "Origin Jumpworks", "Roberts Space Industries", "Tumbril",
    ]
    matches = [m for m in MANUFACTURERS if current.lower() in m.lower()]
    choices = [app_commands.Choice(name=m, value=m) for m in matches[:24]]
    if current and not any(c.name.lower() == current.lower() for c in choices):
        choices.insert(0, app_commands.Choice(name=f'Search: "{current}"', value=current))
    return choices[:25]


def _add_header(search: str, page: int, total_pages: int, total_results: int, pending: list[str]) -> str:
    hint = f' matching **{shorten(search, 100)}**' if search else ''
    header = f"**Ships{hint}** ({total_results} found) — tick your picks, then hit Confirm:"
    if total_pages > 1:
        header += f"\nPage {page + 1} of {total_pages} — use the buttons to browse."
    if pending:
        header += f"\n\n📋 **Pending ({len(pending)}):** {join_limited(pending, 1500)}"
    return header


class AddShipSelect(discord.ui.Select):
    def __init__(self, all_ships: list[str], page: int, pending: list[str]):
        page_slice = all_ships[page * 25:(page + 1) * 25]
        if page_slice:
            options = [
                discord.SelectOption(label=name, value=name, default=(name in pending))
                for name in page_slice
            ]
            placeholder = "Tick the ships you want to add..."
            disabled = False
        else:
            options = [discord.SelectOption(label="No ships found for that search", value="__none__")]
            placeholder = "No results — try a different search term"
            disabled = True
        super().__init__(
            placeholder=placeholder,
            min_values=0,
            max_values=len(options),
            options=options,
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction):
        view: ShipPickerView = self.view
        if interaction.user.id != view.user_id:
            await interaction.response.send_message("This picker isn't yours.", ephemeral=True)
            return
        # Update pending: remove anything on this page that was deselected,
        # add anything newly selected. Ships on other pages are untouched.
        page_ships = {opt.value for opt in self.options if opt.value != "__none__"}
        chosen = set(v for v in self.values if v != "__none__")
        view.pending = [s for s in view.pending if s not in page_ships] + list(chosen)
        view.confirm_button.disabled = not view.pending
        await interaction.response.edit_message(
            content=_add_header(view.search, view.page, view.total_pages, len(view.all_ships), view.pending),
            view=view,
        )


class ShipPickerView(discord.ui.View):
    def __init__(self, guild_id: int, user_id: int, all_ships: list[str], search: str,
                 page: int = 0, pending: list[str] | None = None):
        super().__init__(timeout=120)
        self.guild_id = guild_id
        self.user_id = user_id
        self.all_ships = all_ships
        self.search = search
        self.page = page
        self.pending: list[str] = pending or []
        self.total_pages = max(1, -(-len(all_ships) // 25))
        self.message: discord.InteractionMessage | None = None

        self.select = AddShipSelect(all_ships, page, self.pending)
        self.add_item(self.select)

        # Confirm starts disabled until something is selected
        self.confirm_button.disabled = not self.pending

        if self.total_pages > 1:
            self.prev_button.disabled = page == 0
            self.next_button.disabled = page >= self.total_pages - 1
        else:
            self.remove_item(self.prev_button)
            self.remove_item(self.next_button)

    def _switch_page(self, new_page: int) -> "ShipPickerView":
        new_view = ShipPickerView(
            self.guild_id, self.user_id, self.all_ships, self.search, new_page, self.pending
        )
        new_view.message = self.message
        return new_view

    @discord.ui.button(label="✅ Confirm", style=discord.ButtonStyle.success, row=1, disabled=True)
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This picker isn't yours.", ephemeral=True)
            return
        lines = []
        for name in self.pending:
            new_qty = await db.fleet_add(DB_PATH, self.guild_id, self.user_id, name, 1)
            lines.append(f"• {name} (now {new_qty}x)")
        for item in self.children:
            item.disabled = True
        result = "✅ **Added to your fleet:**\n" + join_limited(lines, 1800, "\n")
        result += "\n\n*Run `/addshipsmenu` again to add more.*"
        await interaction.response.edit_message(content=result, view=self)
        self.stop()

    @discord.ui.button(label="🔄 Restart", style=discord.ButtonStyle.secondary, row=1)
    async def restart_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This picker isn't yours.", ephemeral=True)
            return
        new_view = ShipPickerView(self.guild_id, self.user_id, self.all_ships, self.search, self.page)
        new_view.message = self.message
        await interaction.response.edit_message(
            content=_add_header(self.search, self.page, self.total_pages, len(self.all_ships), []),
            view=new_view,
        )

    @discord.ui.button(label="◀ Prev", style=discord.ButtonStyle.secondary, row=2)
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This picker isn't yours.", ephemeral=True)
            return
        new_view = self._switch_page(self.page - 1)
        await interaction.response.edit_message(
            content=_add_header(self.search, new_view.page, new_view.total_pages, len(self.all_ships), self.pending),
            view=new_view,
        )

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary, row=2)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This picker isn't yours.", ephemeral=True)
            return
        new_view = self._switch_page(self.page + 1)
        await interaction.response.edit_message(
            content=_add_header(self.search, new_view.page, new_view.total_pages, len(self.all_ships), self.pending),
            view=new_view,
        )

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(
                    content="*Picker expired — run `/addshipsmenu` again.*", view=self
                )
            except discord.HTTPException:
                pass


@bot.tree.command(name="addshipsmenu", description="Pick multiple ships from a dropdown to add to your fleet")
@app_commands.describe(search="Filter by manufacturer or ship name (e.g. Drake, Carrack)")
@app_commands.autocomplete(search=manufacturer_autocomplete)
async def addshipsmenu(interaction: discord.Interaction, search: str = ""):
    all_matches = await db.catalog_search(DB_PATH, search, limit=500)
    view = ShipPickerView(interaction.guild_id, interaction.user.id, all_matches, search)
    await interaction.response.send_message(
        _add_header(search, 0, view.total_pages, len(all_matches), []),
        view=view,
        ephemeral=True,
    )
    view.message = await interaction.original_response()


@bot.tree.command(name="setship", description="Set the exact quantity of a ship you own (0 removes it)")
@app_commands.describe(ship="Ship name", quantity="Exact quantity (0 to remove)")
@app_commands.autocomplete(ship=ship_autocomplete)
async def setship(interaction: discord.Interaction, ship: str, quantity: app_commands.Range[int, 0, 999]):
    canonical = await db.catalog_resolve(DB_PATH, ship)
    if canonical is None:
        await interaction.response.send_message(
            f"⚠️ I don't recognize **{ship}** as a ship.", ephemeral=True
        )
        return

    await db.fleet_set(DB_PATH, interaction.guild_id, interaction.user.id, canonical, quantity)
    if quantity == 0:
        await interaction.response.send_message(f"🗑️ Removed **{canonical}** from your fleet.")
    else:
        await interaction.response.send_message(f"✅ Set **{canonical}** to **{quantity}x**.")


@bot.tree.command(name="removeship", description="Remove a ship from your fleet entirely")
@app_commands.describe(ship="Ship name")
@app_commands.autocomplete(ship=my_ship_autocomplete)
async def removeship(interaction: discord.Interaction, ship: str):
    canonical = await db.catalog_resolve(DB_PATH, ship) or ship
    removed = await db.fleet_remove(DB_PATH, interaction.guild_id, interaction.user.id, canonical)
    if removed:
        await interaction.response.send_message(f"🗑️ Removed **{canonical}** from your fleet.")
    else:
        await interaction.response.send_message(
            f"You don't have **{canonical}** registered.", ephemeral=True
        )


# --- Bulk removal menu -------------------------------------------------------
# Selection is staged — picking from the dropdown previews the removal but
# nothing is deleted until ✅ Confirm is clicked. 🔄 Restart clears picks.

def _remove_header(fleet: list, page: int, total_pages: int, pending: list[str]) -> str:
    header = f"**Your fleet** — tick ships to remove ({len(fleet)} type(s) registered)"
    if total_pages > 1:
        header += f"\nPage {page + 1} of {total_pages} — use the buttons to browse."
    if pending:
        header += f"\n\n🗑️ **Pending removal ({len(pending)}):** {join_limited(pending, 1500)}"
    return header


class RemoveShipSelect(discord.ui.Select):
    def __init__(self, fleet: list[tuple[str, int]], page: int, pending: list[str]):
        self.total_pages = max(1, -(-len(fleet) // 25))
        page_slice = fleet[page * 25:(page + 1) * 25]
        options = [
            discord.SelectOption(
                label=name,
                value=name,
                description=f"You own {qty}x",
                default=(name in pending),
            )
            for name, qty in page_slice
        ]
        super().__init__(
            placeholder="Tick the ships you want to remove...",
            min_values=0,
            max_values=len(options),
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        view: RemoveShipView = self.view
        if interaction.user.id != view.user_id:
            await interaction.response.send_message("This menu isn't yours.", ephemeral=True)
            return
        page_ships = {opt.value for opt in self.options}
        chosen = set(self.values)
        view.pending = [s for s in view.pending if s not in page_ships] + list(chosen)
        view.confirm_button.disabled = not view.pending
        await interaction.response.edit_message(
            content=_remove_header(view.fleet, view.page, view.select.total_pages, view.pending),
            view=view,
        )


class RemoveShipView(discord.ui.View):
    def __init__(self, guild_id: int, user_id: int, fleet: list[tuple[str, int]],
                 page: int = 0, pending: list[str] | None = None):
        super().__init__(timeout=120)
        self.guild_id = guild_id
        self.user_id = user_id
        self.fleet = fleet
        self.page = page
        self.pending: list[str] = pending or []
        self.message: discord.InteractionMessage | None = None
        self.select = RemoveShipSelect(fleet, page, self.pending)
        self.add_item(self.select)

        self.confirm_button.disabled = not self.pending

        if self.select.total_pages > 1:
            self.prev_button.disabled = page == 0
            self.next_button.disabled = page >= self.select.total_pages - 1
        else:
            self.remove_item(self.prev_button)
            self.remove_item(self.next_button)

    def _switch_page(self, new_page: int) -> "RemoveShipView":
        new_view = RemoveShipView(self.guild_id, self.user_id, self.fleet, new_page, self.pending)
        new_view.message = self.message
        return new_view

    @discord.ui.button(label="✅ Confirm", style=discord.ButtonStyle.danger, row=1, disabled=True)
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This menu isn't yours.", ephemeral=True)
            return
        removed_lines = []
        for name in self.pending:
            await db.fleet_remove(DB_PATH, self.guild_id, self.user_id, name)
            removed_lines.append(f"• {name}")
        for item in self.children:
            item.disabled = True
        result = "🗑️ **Removed from your fleet:**\n" + join_limited(removed_lines, 1800, "\n")
        result += "\n\n*Run `/removeshipsmenu` again to remove more.*"
        await interaction.response.edit_message(content=result, view=self)
        self.stop()

    @discord.ui.button(label="🔄 Restart", style=discord.ButtonStyle.secondary, row=1)
    async def restart_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This menu isn't yours.", ephemeral=True)
            return
        new_view = RemoveShipView(self.guild_id, self.user_id, self.fleet, self.page)
        new_view.message = self.message
        await interaction.response.edit_message(
            content=_remove_header(self.fleet, self.page, self.select.total_pages, []),
            view=new_view,
        )

    @discord.ui.button(label="◀ Prev", style=discord.ButtonStyle.secondary, row=2)
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This menu isn't yours.", ephemeral=True)
            return
        new_view = self._switch_page(self.page - 1)
        await interaction.response.edit_message(
            content=_remove_header(self.fleet, new_view.page, new_view.select.total_pages, self.pending),
            view=new_view,
        )

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary, row=2)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This menu isn't yours.", ephemeral=True)
            return
        new_view = self._switch_page(self.page + 1)
        await interaction.response.edit_message(
            content=_remove_header(self.fleet, new_view.page, new_view.select.total_pages, self.pending),
            view=new_view,
        )

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(
                    content="*Menu expired — run `/removeshipsmenu` again.*", view=self
                )
            except discord.HTTPException:
                pass


@bot.tree.command(name="removeshipsmenu", description="Pick ships to remove from your fleet via a dropdown")
async def removeshipsmenu(interaction: discord.Interaction):
    fleet = await db.fleet_get_user(DB_PATH, interaction.guild_id, interaction.user.id)
    if not fleet:
        await interaction.response.send_message(
            "You don't have any ships registered yet.", ephemeral=True
        )
        return

    view = RemoveShipView(interaction.guild_id, interaction.user.id, fleet)
    await interaction.response.send_message(
        _remove_header(fleet, 0, view.select.total_pages, []), view=view, ephemeral=True
    )
    view.message = await interaction.original_response()


@bot.tree.command(name="myfleet", description="Show your own registered fleet")
async def myfleet(interaction: discord.Interaction):
    fleet = await db.fleet_get_user(DB_PATH, interaction.guild_id, interaction.user.id)
    if not fleet:
        await interaction.response.send_message(
            "You haven't registered any ships yet. Use `/addship` to add one.", ephemeral=True
        )
        return

    await send_list_embed(
        interaction,
        title=f"{interaction.user.display_name}'s Fleet",
        lines=[f"{qty}x {name}" for name, qty in fleet],
        color=discord.Color.blue(),
        footer=f"{sum(q for _, q in fleet)} ship(s) total across {len(fleet)} type(s)",
    )


@bot.tree.command(name="fleet", description="Show another member's registered fleet")
@app_commands.describe(member="The member to look up")
async def fleet(interaction: discord.Interaction, member: discord.Member):
    fleet_rows = await db.fleet_get_user(DB_PATH, interaction.guild_id, member.id)
    if not fleet_rows:
        await interaction.response.send_message(
            f"{member.display_name} hasn't registered any ships yet.", ephemeral=True
        )
        return

    await send_list_embed(
        interaction,
        title=f"{member.display_name}'s Fleet",
        lines=[f"{qty}x {name}" for name, qty in fleet_rows],
        color=discord.Color.blue(),
        footer=f"{sum(q for _, q in fleet_rows)} ship(s) total across {len(fleet_rows)} type(s)",
    )


@bot.tree.command(name="whohas", description="See who in this server owns a given ship")
@app_commands.describe(ship="Ship name")
@app_commands.autocomplete(ship=ship_autocomplete)
async def whohas(interaction: discord.Interaction, ship: str):
    canonical = await db.catalog_resolve(DB_PATH, ship)
    if canonical is None:
        await interaction.response.send_message(
            f"⚠️ I don't recognize **{ship}** as a ship.", ephemeral=True
        )
        return

    owners = await db.fleet_get_owners(DB_PATH, interaction.guild_id, canonical)
    if not owners:
        await interaction.response.send_message(f"Nobody has registered a **{canonical}** yet.")
        return

    lines = [f"{fmt_member(interaction.guild, uid)} — {qty}x" for uid, qty in owners]
    await send_list_embed(
        interaction,
        title=f"Who has: {canonical}",
        lines=lines,
        color=discord.Color.green(),
        footer=f"{len(owners)} member(s) own a {canonical}",
    )


@bot.tree.command(name="compare", description="Find ships you and another member both own")
@app_commands.describe(member="The member to compare your fleet against")
async def compare(interaction: discord.Interaction, member: discord.Member):
    if member.id == interaction.user.id:
        await interaction.response.send_message("Pick someone other than yourself!", ephemeral=True)
        return

    common = await db.fleet_common_ships(DB_PATH, interaction.guild_id, interaction.user.id, member.id)
    if not common:
        await interaction.response.send_message(
            f"You and {member.display_name} have no ships in common."
        )
        return

    lines = [f"**{name}** — you: {qa}x, {member.display_name}: {qb}x" for name, qa, qb in common]
    await send_list_embed(
        interaction,
        title=f"Ships in common: {interaction.user.display_name} & {member.display_name}",
        lines=lines,
        color=discord.Color.purple(),
        footer=f"{len(common)} ship type(s) in common",
    )


@bot.tree.command(
    name="compareall",
    description="See which members share the most ships with you, without picking one",
)
@app_commands.describe(member="Optional: check matches for this member instead of yourself")
async def compareall(interaction: discord.Interaction, member: discord.Member = None):
    target = member or interaction.user
    rows = await db.fleet_common_with_all(DB_PATH, interaction.guild_id, target.id)

    if not rows:
        await interaction.response.send_message(
            f"No one else in this server shares any ships with {target.display_name} yet."
        )
        return

    lines = []
    for other_user_id, count, ship_names in rows[:15]:
        name = fmt_member(interaction.guild, other_user_id)
        shown = ship_names if len(ship_names) <= 150 else ship_names[:150] + "…"
        lines.append(f"**{name}** — {count} in common ({shown})")

    embed = discord.Embed(
        title=f"Who shares ships with {target.display_name}",
        description="\n".join(lines),
        color=discord.Color.purple(),
    )
    footer = f"{len(rows)} member(s) share at least one ship"
    if len(rows) > 15:
        footer += " — showing top 15"
    embed.set_footer(text=footer)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="fleetstats", description="Server-wide fleet overview")
async def fleetstats(interaction: discord.Interaction):
    stats = await db.fleet_stats(DB_PATH, interaction.guild_id)
    if stats["total_ships"] == 0:
        await interaction.response.send_message("No ships have been registered in this server yet.")
        return

    top_ships = "\n".join(f"{name} — {total}x" for name, total in stats["top_ships"]) or "—"
    top_pilots = "\n".join(
        f"{fmt_member(interaction.guild, uid)} — {total}x" for uid, total in stats["top_pilots"]
    ) or "—"

    embed = discord.Embed(title="🚀 Server Fleet Stats", color=discord.Color.gold())
    embed.add_field(name="Total ships registered", value=str(stats["total_ships"]), inline=True)
    embed.add_field(name="Unique ship types", value=str(stats["unique_ships"]), inline=True)
    embed.add_field(name="Pilots tracked", value=str(stats["total_pilots"]), inline=True)
    embed.add_field(name="Most-owned ships", value=top_ships, inline=False)
    embed.add_field(name="Biggest fleets", value=top_pilots, inline=False)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="shipcatalog", description="Search the list of ships this bot recognizes")
@app_commands.describe(search="Optional text to filter by")
async def shipcatalog(interaction: discord.Interaction, search: str = ""):
    if search:
        names = await db.catalog_search(DB_PATH, search, limit=50)
    else:
        names = await db.catalog_all(DB_PATH)

    if not names:
        await interaction.response.send_message("No matching ships found in the catalog.", ephemeral=True)
        return

    text = ", ".join(names)
    if len(text) > 3900:
        text = text[:3900] + "… (list truncated, use /shipcatalog search to narrow it down)"

    embed = discord.Embed(title="Recognized Ships", description=text, color=discord.Color.dark_teal())
    embed.set_footer(text=f"{len(names)} ship(s) shown")
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="intro", description="Learn what this bot does and see all available commands")
async def intro(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🚀 Star Citizen Fleet Manager",
        description=(
            "Track every ship in the org, find out who owns what, see who you share ships "
            "with, and look up detailed ship stats — all from Discord.\n\n"
            "All commands use autocomplete dropdowns so you never have to type a ship name "
            "from scratch."
        ),
        color=discord.Color.blurple(),
    )

    embed.add_field(
        name="📋 Managing Your Fleet",
        value=(
            "`/addship` — Add a single ship (with optional quantity)\n"
            "`/addships` — Paste a list or upload a fleet file, then check it before saving\n"
            "`/addshipsmenu` — Pick ships from a browsable dropdown menu\n"
            "`/setship` — Set the exact quantity of a ship you own\n"
            "`/removeship` — Remove a single ship from your fleet\n"
            "`/removeshipsmenu` — Remove multiple ships via a dropdown menu"
        ),
        inline=False,
    )

    embed.add_field(
        name="🔍 Viewing Fleets",
        value=(
            "`/myfleet` — Show your own registered fleet\n"
            "`/fleet @member` — Show another member's fleet"
        ),
        inline=False,
    )

    embed.add_field(
        name="🤝 Finding Common Ground",
        value=(
            "`/whohas <ship>` — See every member who owns a given ship\n"
            "`/compare @member` — See which ships you and another member both own\n"
            "`/compareall` — See who in the server shares the most ships with you"
        ),
        inline=False,
    )

    embed.add_field(
        name="📊 Stats & Info",
        value=(
            "`/fleetstats` — Server-wide totals, most-owned ships, biggest fleets\n"
            "`/shipinfo <ship>` — Live stats, loadout, speeds, weapons & prices for any ship\n"
            "`/shipcatalog` — Browse or search the full list of recognized ships"
        ),
        inline=False,
    )

    embed.add_field(
        name="⚙️ Admin Only",
        value=(
            "`/addshiptype` — Add a new ship to the recognized list\n"
            "`/removeshiptype` — Remove a ship from the recognized list\n"
            "`/updatecatalog` — Sync the ship list from the Star Citizen Wiki API\n"
            "*Requires the Manage Server permission.*"
        ),
        inline=False,
    )

    embed.set_footer(text="Ship data powered by api.star-citizen.wiki • Not affiliated with CIG")
    await interaction.response.send_message(embed=embed)


# ---------------------------------------------------------------------------
# Ship info — live data from api.star-citizen.wiki
# ---------------------------------------------------------------------------

SC_API = "https://api.star-citizen.wiki/api"


async def fetch_ship_data(ship_name: str) -> dict | None:
    """Fetch ship data from the Star Citizen Wiki API. Returns the best-matching ship dict or None."""
    url = f"{SC_API}/vehicles"
    params = {"filter[name]": ship_name}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    return None
                payload = await resp.json(content_type=None)
                ships = payload.get("data", [])
                if not ships:
                    return None
                # Prefer exact name match, fall back to first result
                for ship in ships:
                    if ship.get("name", "").lower() == ship_name.lower():
                        return ship
                return ships[0]
    except Exception as exc:
        log.warning(f"Ship API fetch failed for '{ship_name}': {exc}")
        return None


def _safe(val, fallback="?"):
    return val if val is not None else fallback


def build_ship_embed(ship: dict) -> discord.Embed:
    name        = ship.get("name", "Unknown")
    mfr         = (ship.get("manufacturer") or {}).get("name", "Unknown")
    role        = ship.get("role") or ""
    career      = ship.get("career") or ""
    web_url     = ship.get("web_url") or ""
    version     = ship.get("version") or ""

    # Description — first sentence only to keep embed tidy
    raw_desc = ((ship.get("description") or {}).get("en_EN") or
                (ship.get("game_description") or {}).get("en_EN") or "")
    first_sentence = raw_desc.split(".")[0] + "." if raw_desc else ""
    short_desc = first_sentence[:300] + "…" if len(first_sentence) > 300 else first_sentence

    embed = discord.Embed(
        title=name,
        description=short_desc or None,
        color=discord.Color.dark_gold(),
        url=web_url or None,
    )
    embed.set_author(name=mfr)

    # Role / career
    role_str = " / ".join(filter(None, [career, role]))
    if role_str:
        embed.add_field(name="Role", value=role_str, inline=True)

    # Status & size
    status = ((ship.get("production_status") or {}).get("en_EN") or "").replace("-", " ").title()
    if status:
        embed.add_field(name="Status", value=status, inline=True)

    size_label = ((ship.get("size") or {}).get("en_EN") or "").title()
    size_class = ship.get("size_class")
    size_str = " ".join(filter(None, [size_label, f"(S{size_class})" if size_class else ""]))
    if size_str:
        embed.add_field(name="Size", value=size_str, inline=True)

    # Dimensions
    dims = ship.get("sizes") or {}
    if dims.get("length"):
        embed.add_field(
            name="📐 Dimensions",
            value=f"{dims['length']}m × {dims.get('beam', '?')}m × {dims.get('height', '?')}m",
            inline=True,
        )

    # Crew
    crew = ship.get("crew") or {}
    if crew.get("min") is not None:
        lo, hi = crew["min"], crew.get("max")
        embed.add_field(name="👥 Crew", value=str(lo) if lo == hi else f"{lo}–{_safe(hi)}", inline=True)

    # Cargo
    cargo = ship.get("cargo_capacity")
    if cargo is not None:
        embed.add_field(name="📦 Cargo", value=f"{cargo} SCU", inline=True)

    # Speed
    speed = ship.get("speed") or {}
    if speed.get("scm"):
        embed.add_field(
            name="⚡ Speed",
            value=f"SCM: {speed['scm']} m/s\nMax: {_safe(speed.get('max'))} m/s",
            inline=True,
        )

    # Durability
    hull_hp   = ship.get("health")
    shield_hp = ship.get("shield_hp")
    hp_lines  = []
    if hull_hp:   hp_lines.append(f"Hull: {hull_hp:,} HP")
    if shield_hp: hp_lines.append(f"Shield: {shield_hp:,} HP")
    if hp_lines:
        embed.add_field(name="🛡️ Durability", value="\n".join(hp_lines), inline=True)

    # Quantum drive
    qdata = ship.get("quantum") or {}
    if qdata.get("quantum_speed"):
        q_speed_Mm  = qdata["quantum_speed"] / 1_000_000
        q_range_Gm  = (qdata.get("quantum_range") or 0) / 1_000_000_000
        q_spool     = qdata.get("quantum_spool_time", "?")
        embed.add_field(
            name="🔮 Quantum Drive",
            value=f"Speed: {q_speed_Mm:.0f} Mm/s\nRange: {q_range_Gm:.0f} Gm\nSpool: {q_spool}s",
            inline=True,
        )

    # Weapons — fixed guns
    weaponry    = ship.get("weaponry") or {}
    fixed       = weaponry.get("fixed_weapons") or {}
    weapons_raw = fixed.get("weapons") or []
    pilot_dps   = weaponry.get("pilot_dps") or 0

    if weapons_raw:
        counts: dict[str, int] = {}
        for w in weapons_raw:
            n = w.get("name", "Unknown weapon")
            counts[n] = counts.get(n, 0) + 1
        lines = [f"{'x'+str(c)+' ' if c > 1 else ''}{n}" for n, c in counts.items()]
        if pilot_dps:
            lines.append(f"**Total DPS: {pilot_dps:.0f}**")
        weapons_text = "\n".join(lines)
        embed.add_field(name="🔫 Weapons", value=weapons_text[:1024], inline=False)

    # Missiles
    missiles = weaponry.get("missiles") or {}
    if missiles.get("count"):
        m_dmg     = missiles.get("damage") or {}
        total_dmg = m_dmg.get("total") or 0
        m_str     = f"{missiles['count']} missiles"
        if total_dmg:
            m_str += f"\nTotal damage: {total_dmg:,}"
        embed.add_field(name="🚀 Missiles", value=m_str, inline=True)

    # Components — pull the interesting slots from ports
    TYPE_LABELS = {
        "PowerPlant":   "Power Plant",
        "Shield":       "Shield",
        "QuantumDrive": "Quantum Drive",
        "Cooler":       "Cooler",
    }
    seen_types: set[str] = set()
    comp_lines: list[str] = []
    for port in (ship.get("ports") or []):
        ptype = port.get("type", "")
        if ptype not in TYPE_LABELS or ptype in seen_types:
            continue
        item = port.get("equipped_item") or {}
        item_name = item.get("name") or ""
        if not item_name or "<= PLACEHOLDER =>" in item_name:
            continue
        comp_lines.append(f"{TYPE_LABELS[ptype]}: {item_name}")
        seen_types.add(ptype)

    if comp_lines:
        embed.add_field(name="🔧 Stock Components", value="\n".join(comp_lines), inline=True)

    # Price
    msrp     = ship.get("msrp")
    uex      = ship.get("uex_prices") or {}
    purchase = (uex.get("purchase") or [])
    price_lines = []
    if msrp:
        price_lines.append(f"Pledge: ${msrp}")
    if purchase and purchase[0].get("price_buy"):
        price_lines.append(f"In-game: {purchase[0]['price_buy']:,} aUEC")
    if price_lines:
        embed.add_field(name="💰 Price", value="\n".join(price_lines), inline=True)

    # Thumbnail
    images = ship.get("images") or []
    if images and images[0].get("thumbnail_url"):
        embed.set_thumbnail(url=images[0]["thumbnail_url"])

    footer = "Data from api.star-citizen.wiki"
    if version:
        footer += f" • {version}"
    embed.set_footer(text=footer)

    return embed


@bot.tree.command(name="shipinfo", description="Look up stats, loadout and specs for any Star Citizen ship")
@app_commands.describe(ship="Ship name")
@app_commands.autocomplete(ship=ship_autocomplete)
async def shipinfo(interaction: discord.Interaction, ship: str):
    await interaction.response.defer()
    ship = await db.catalog_resolve(DB_PATH, ship) or ship
    data = await fetch_ship_data(ship)
    if data is None:
        await interaction.followup.send(
            f"⚠️ Couldn't find data for **{ship}**. The API may be down, or the ship name "
            f"might not match exactly — try the autocomplete list.",
            ephemeral=True,
        )
        return
    embed = build_ship_embed(data)
    await interaction.followup.send(embed=embed)


# ---------------------------------------------------------------------------
# Admin commands — catalog maintenance
# ---------------------------------------------------------------------------

@bot.tree.command(
    name="updatecatalog",
    description="[Admin] Sync the ship catalog from api.star-citizen.wiki and add any missing ships"
)
@app_commands.checks.has_permissions(manage_guild=True)
async def updatecatalog(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    live: list[tuple[str, str]] = []
    page = 1

    # Fetch everything before saving, so a failure part-way changes nothing.
    try:
        async with aiohttp.ClientSession() as session:
            while True:
                async with session.get(
                    f"{SC_API}/vehicles",
                    params={"page[number]": page},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status != 200:
                        log.warning(f"updatecatalog: API returned HTTP {resp.status} on page {page}")
                        await interaction.followup.send(
                            f"⚠️ The ship API returned an error (HTTP {resp.status}) on page {page}. "
                            f"Nothing was changed. Try again later.",
                            ephemeral=True,
                        )
                        return
                    payload = await resp.json(content_type=None)

                for ship in payload.get("data", []):
                    name = (ship.get("name") or "").strip()
                    if name:
                        live.append((name, (ship.get("manufacturer") or {}).get("name") or "Unknown"))

                if page >= payload.get("meta", {}).get("last_page", 1):
                    break
                page += 1
    except Exception as exc:
        log.exception("updatecatalog API error", exc_info=exc)
        await interaction.followup.send(
            f"⚠️ Couldn't read page {page} from the ship API. Nothing was changed. Try again later.",
            ephemeral=True,
        )
        return

    added, renames = plan_catalog_sync(
        await db.catalog_all(DB_PATH), live, await db.alias_all(DB_PATH)
    )
    await db.catalog_sync(DB_PATH, added, renames)

    if not added and not renames:
        await interaction.followup.send("✅ The catalog is already up to date.", ephemeral=True)
        return

    parts = []
    if added:
        lines = [f"• {name} ({manufacturer})" for name, manufacturer in added]
        parts.append(f"**{len(added)} new ship(s) added:**\n" + join_limited(lines, 2000, "\n"))
    if renames:
        lines = [f"• {old} → {new}" for old, new in renames.items()]
        parts.append(
            f"**{len(renames)} ship(s) renamed**, including in members' fleets:\n"
            + join_limited(lines, 1800, "\n")
        )
    await interaction.followup.send(
        embed=discord.Embed(
            title="✅ Catalog Updated", description="\n\n".join(parts), color=discord.Color.green()
        ),
        ephemeral=True,
    )


async def manufacturer_name_autocomplete(interaction: discord.Interaction, current: str):
    """Autocomplete for the manufacturer field on /addshiptype — suggests existing names plus free entry."""
    MANUFACTURERS = [
        "Aegis Dynamics", "Anvil Aerospace", "Aopoa", "Argo Astronautics",
        "Banu", "Consolidated Outland", "Crusader Industries", "Drake Interplanetary",
        "Esperia", "Gatac", "Greycat Industrial", "Grey's", "Kruger Intergalactic",
        "MISC", "Mirai", "Origin Jumpworks", "Roberts Space Industries", "Tumbril",
    ]
    matches = [m for m in MANUFACTURERS if current.lower() in m.lower()]
    choices = [app_commands.Choice(name=m, value=m) for m in matches[:24]]
    # Allow typing a brand-new manufacturer name not in the list
    if current and not any(c.name.lower() == current.lower() for c in choices):
        choices.insert(0, app_commands.Choice(name=f'New: "{current}"', value=current))
    return choices[:25]


@bot.tree.command(name="addshiptype", description="[Admin] Add a new ship to the recognized catalog")
@app_commands.describe(
    name="Exact ship name as it should appear",
    manufacturer="Manufacturer — pick from the list or type a new one",
)
@app_commands.autocomplete(manufacturer=manufacturer_name_autocomplete)
@app_commands.checks.has_permissions(manage_guild=True)
async def addshiptype(interaction: discord.Interaction, name: str, manufacturer: str = "Unknown"):
    added = await db.catalog_add(DB_PATH, name, manufacturer)
    if added:
        await interaction.response.send_message(
            f"✅ Added **{name}** ({manufacturer}) to the ship catalog."
        )
    else:
        await interaction.response.send_message(f"**{name}** is already in the catalog.", ephemeral=True)


@bot.tree.command(name="removeshiptype", description="[Admin] Remove a ship from the recognized catalog")
@app_commands.describe(name="Exact ship name to remove")
@app_commands.autocomplete(name=ship_autocomplete)
@app_commands.checks.has_permissions(manage_guild=True)
async def removeshiptype(interaction: discord.Interaction, name: str):
    removed = await db.catalog_remove(DB_PATH, name)
    if removed:
        await interaction.response.send_message(
            f"🗑️ Removed **{name}** from the catalog. (Existing fleet entries for it are untouched.)"
        )
    else:
        await interaction.response.send_message(f"**{name}** wasn't in the catalog.", ephemeral=True)


@updatecatalog.error
@addshiptype.error
@removeshiptype.error
async def admin_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        message = "You need the **Manage Server** permission to do that."
    else:
        log.exception("Unhandled command error", exc_info=error)
        message = "Something went wrong running that command."
    # /updatecatalog defers first, so the initial response may already be used up.
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN is not set. Copy .env.example to .env and fill it in.")
    bot.run(TOKEN)
