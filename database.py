"""
Database layer for the Fleet Manager bot.

Uses aiosqlite so DB calls don't block the bot's event loop.

Tables:
    ship_catalog(name TEXT PRIMARY KEY, manufacturer TEXT)
        -- the master list of recognized ship/vehicle names (global, shared
        -- across every server the bot is in, since it's the same game).

    fleet(id INTEGER PK, guild_id INTEGER, user_id INTEGER,
          ship_name TEXT, quantity INTEGER, updated_at TEXT)
        -- who owns what, scoped per-server.
        -- UNIQUE(guild_id, user_id, ship_name)

    ship_alias(old_name TEXT PRIMARY KEY, ship_name TEXT)
        -- former names of ships in the catalog, so they still work when typed
        -- and aren't added again as separate ships.
"""

import os
import sqlite3

import aiosqlite
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS ship_catalog (
    name TEXT PRIMARY KEY,
    manufacturer TEXT
);

CREATE TABLE IF NOT EXISTS fleet (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    ship_name TEXT NOT NULL,
    quantity INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    UNIQUE(guild_id, user_id, ship_name)
);

CREATE TABLE IF NOT EXISTS ship_alias (
    old_name TEXT PRIMARY KEY COLLATE NOCASE,
    ship_name TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_fleet_guild_ship ON fleet(guild_id, ship_name);
CREATE INDEX IF NOT EXISTS idx_fleet_guild_user ON fleet(guild_id, user_id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def init_db(db_path: str):
    async with aiosqlite.connect(db_path) as db:
        await db.executescript(SCHEMA)
        await db.commit()


async def seed_catalog(db_path: str, ships: list[tuple[str, str]]):
    """Insert seed ships into the catalog, ignoring ones that already exist under any name."""
    async with aiosqlite.connect(db_path) as db:
        for name, manufacturer in ships:
            if await _find_ship(db, name) is None:
                await db.execute(
                    "INSERT INTO ship_catalog (name, manufacturer) VALUES (?, ?)", (name, manufacturer)
                )
        await db.commit()


async def _find_ship(db, name: str) -> str | None:
    """Catalog name matching `name`, or the ship that `name` used to refer to."""
    cur = await db.execute("SELECT name FROM ship_catalog WHERE name = ? COLLATE NOCASE", (name,))
    row = await cur.fetchone()
    if row is None:
        cur = await db.execute(
            "SELECT c.name FROM ship_alias a "
            "JOIN ship_catalog c ON c.name = a.ship_name COLLATE NOCASE WHERE a.old_name = ?",
            (name,),
        )
        row = await cur.fetchone()
    return row[0] if row else None


# ---------- Merging ships listed under two names ----------

async def _rename_ship(db, old: str, new: str) -> int:
    """Move everything from `old` to `new`. Returns how many fleet entries moved."""
    if old.lower() == new.lower():
        return 0
    cur = await db.execute("SELECT name FROM ship_catalog WHERE name = ? COLLATE NOCASE", (new,))
    row = await cur.fetchone()
    if row:
        new = row[0]
    else:
        cur = await db.execute("SELECT manufacturer FROM ship_catalog WHERE name = ? COLLATE NOCASE", (old,))
        row = await cur.fetchone()
        await db.execute(
            "INSERT INTO ship_catalog (name, manufacturer) VALUES (?, ?)", (new, row[0] if row else "Unknown")
        )
    # A member who has both names keeps both quantities, added together.
    await db.execute(
        "INSERT INTO fleet (guild_id, user_id, ship_name, quantity, updated_at) "
        "SELECT guild_id, user_id, ?, quantity, updated_at FROM fleet WHERE ship_name = ? COLLATE NOCASE "
        "ON CONFLICT(guild_id, user_id, ship_name) DO UPDATE SET quantity=quantity+excluded.quantity",
        (new, old),
    )
    cur = await db.execute("DELETE FROM fleet WHERE ship_name = ? COLLATE NOCASE", (old,))
    moved = cur.rowcount
    await db.execute("DELETE FROM ship_catalog WHERE name = ? COLLATE NOCASE", (old,))
    await db.execute("UPDATE ship_alias SET ship_name = ? WHERE ship_name = ? COLLATE NOCASE", (new, old))
    await db.execute("DELETE FROM ship_alias WHERE old_name = ?", (new,))
    await db.execute("INSERT OR REPLACE INTO ship_alias (old_name, ship_name) VALUES (?, ?)", (old, new))
    return moved


async def apply_renames(db_path: str, renames: dict[str, str]) -> tuple[int, int]:
    """
    Apply known renames at startup, all or nothing. Backs the database up first
    if there is anything to move. Returns (ships renamed, fleet entries moved).
    """
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute("SELECT name FROM ship_catalog UNION SELECT ship_name FROM fleet")
        present = {row[0].lower() for row in await cur.fetchall()}
        cur = await db.execute("SELECT old_name FROM ship_alias")
        done = {row[0].lower() for row in await cur.fetchall()}
        in_use = [old for old in renames if old.lower() in present]
        if in_use:
            await _backup(db, f"{db_path}.before-ship-merge.bak")
        moved = 0
        for old, new in renames.items():
            if old in in_use or old.lower() not in done:
                moved += await _rename_ship(db, old, new)
        await db.commit()
        return len(in_use), moved


async def _backup(db, path: str):
    """Copy the open database to `path`, keeping any earlier backup there."""
    if os.path.exists(path):
        return
    partial = path + ".partial"
    target = sqlite3.connect(partial, check_same_thread=False)
    try:
        await db.backup(target)
    finally:
        target.close()
    os.replace(partial, path)


async def catalog_sync(db_path: str, ships: list[tuple[str, str]], renames: dict[str, str]):
    """Add `ships` and apply `renames` in one transaction."""
    async with aiosqlite.connect(db_path) as db:
        await db.executemany(
            "INSERT OR IGNORE INTO ship_catalog (name, manufacturer) VALUES (?, ?)", ships
        )
        for old, new in renames.items():
            await _rename_ship(db, old, new)
        await db.commit()


async def alias_all(db_path: str) -> dict[str, str]:
    """Every former name that still leads to a ship in the catalog."""
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            "SELECT a.old_name, c.name FROM ship_alias a "
            "JOIN ship_catalog c ON c.name = a.ship_name COLLATE NOCASE"
        )
        return dict(await cur.fetchall())


# ---------- Catalog management ----------

async def catalog_add(db_path: str, name: str, manufacturer: str = "Unknown") -> bool:
    """Add a new ship to the catalog. Returns False if it already existed."""
    async with aiosqlite.connect(db_path) as db:
        if await _find_ship(db, name):
            return False
        await db.execute(
            "INSERT INTO ship_catalog (name, manufacturer) VALUES (?, ?)",
            (name, manufacturer),
        )
        await db.commit()
        return True


async def catalog_remove(db_path: str, name: str) -> bool:
    """Remove a ship from the catalog. Returns False if it didn't exist."""
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            "DELETE FROM ship_catalog WHERE name = ? COLLATE NOCASE", (name,)
        )
        await db.commit()
        return cur.rowcount > 0


async def catalog_search(db_path: str, query: str, limit: int = 25) -> list[str]:
    """Case-insensitive substring search over ship name AND manufacturer."""
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            "SELECT name FROM ship_catalog "
            "WHERE name LIKE ? COLLATE NOCASE OR manufacturer LIKE ? COLLATE NOCASE "
            "ORDER BY name LIMIT ?",
            (f"%{query}%", f"%{query}%", limit),
        )
        rows = await cur.fetchall()
        return [r[0] for r in rows]


async def catalog_all(db_path: str) -> list[str]:
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute("SELECT name FROM ship_catalog ORDER BY name")
        rows = await cur.fetchall()
        return [r[0] for r in rows]


async def catalog_resolve(db_path: str, name: str) -> str | None:
    """Return the canonical catalog name for `name` (current or former), or None."""
    async with aiosqlite.connect(db_path) as db:
        return await _find_ship(db, name)


# ---------- Fleet management ----------

async def fleet_add(db_path: str, guild_id: int, user_id: int, ship_name: str, qty: int) -> int:
    """Increment qty of ship_name for user. Returns new total quantity."""
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            "SELECT quantity FROM fleet WHERE guild_id=? AND user_id=? AND ship_name=?",
            (guild_id, user_id, ship_name),
        )
        row = await cur.fetchone()
        if row:
            new_qty = row[0] + qty
            await db.execute(
                "UPDATE fleet SET quantity=?, updated_at=? "
                "WHERE guild_id=? AND user_id=? AND ship_name=?",
                (new_qty, _now(), guild_id, user_id, ship_name),
            )
        else:
            new_qty = qty
            await db.execute(
                "INSERT INTO fleet (guild_id, user_id, ship_name, quantity, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (guild_id, user_id, ship_name, qty, _now()),
            )
        await db.commit()
        return new_qty


async def fleet_save_many(
    db_path: str, guild_id: int, user_id: int, ships: dict[str, int], replace: bool = False
):
    """
    Save a whole list in one transaction, so a failure part-way changes nothing.
    Adds to existing quantities, or with replace=True makes the fleet exactly `ships`.
    """
    now = _now()
    async with aiosqlite.connect(db_path) as db:
        if replace:
            await db.execute("DELETE FROM fleet WHERE guild_id=? AND user_id=?", (guild_id, user_id))
        await db.executemany(
            "INSERT INTO fleet (guild_id, user_id, ship_name, quantity, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(guild_id, user_id, ship_name) "
            "DO UPDATE SET quantity=quantity+excluded.quantity, updated_at=excluded.updated_at",
            [(guild_id, user_id, name, qty, now) for name, qty in ships.items()],
        )
        await db.commit()


async def fleet_set(db_path: str, guild_id: int, user_id: int, ship_name: str, qty: int):
    """Set an absolute quantity. qty <= 0 removes the entry."""
    async with aiosqlite.connect(db_path) as db:
        if qty <= 0:
            await db.execute(
                "DELETE FROM fleet WHERE guild_id=? AND user_id=? AND ship_name=?",
                (guild_id, user_id, ship_name),
            )
        else:
            await db.execute(
                "INSERT INTO fleet (guild_id, user_id, ship_name, quantity, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(guild_id, user_id, ship_name) "
                "DO UPDATE SET quantity=excluded.quantity, updated_at=excluded.updated_at",
                (guild_id, user_id, ship_name, qty, _now()),
            )
        await db.commit()


async def fleet_remove(db_path: str, guild_id: int, user_id: int, ship_name: str) -> bool:
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            "DELETE FROM fleet WHERE guild_id=? AND user_id=? AND ship_name=?",
            (guild_id, user_id, ship_name),
        )
        await db.commit()
        return cur.rowcount > 0


async def fleet_get_user(db_path: str, guild_id: int, user_id: int) -> list[tuple[str, int]]:
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            "SELECT ship_name, quantity FROM fleet WHERE guild_id=? AND user_id=? "
            "ORDER BY ship_name",
            (guild_id, user_id),
        )
        return await cur.fetchall()


async def fleet_get_owners(db_path: str, guild_id: int, ship_name: str) -> list[tuple[int, int]]:
    """Returns list of (user_id, quantity) for everyone owning ship_name in guild."""
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            "SELECT user_id, quantity FROM fleet WHERE guild_id=? AND ship_name=? "
            "ORDER BY quantity DESC",
            (guild_id, ship_name),
        )
        return await cur.fetchall()


async def fleet_common_ships(
    db_path: str, guild_id: int, user_a: int, user_b: int
) -> list[tuple[str, int, int]]:
    """Returns list of (ship_name, qty_a, qty_b) owned by both users."""
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            """
            SELECT a.ship_name, a.quantity, b.quantity
            FROM fleet a
            JOIN fleet b ON a.ship_name = b.ship_name AND a.guild_id = b.guild_id
            WHERE a.guild_id = ? AND a.user_id = ? AND b.user_id = ?
            ORDER BY a.ship_name
            """,
            (guild_id, user_a, user_b),
        )
        return await cur.fetchall()


async def fleet_common_with_all(
    db_path: str, guild_id: int, user_id: int
) -> list[tuple[int, int, str]]:
    """
    For `user_id`, find every other member in the guild who shares at least
    one ship with them. Returns list of (other_user_id, common_count,
    comma_joined_ship_names), sorted by most ships in common first.
    """
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            """
            SELECT b.user_id, COUNT(*) as common_count, GROUP_CONCAT(a.ship_name, ', ')
            FROM fleet a
            JOIN fleet b ON a.ship_name = b.ship_name AND a.guild_id = b.guild_id
            WHERE a.guild_id = ? AND a.user_id = ? AND b.user_id != ?
            GROUP BY b.user_id
            ORDER BY common_count DESC
            """,
            (guild_id, user_id, user_id),
        )
        return await cur.fetchall()


async def fleet_stats(db_path: str, guild_id: int) -> dict:
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            "SELECT COALESCE(SUM(quantity), 0), COUNT(DISTINCT user_id), COUNT(DISTINCT ship_name) "
            "FROM fleet WHERE guild_id=?",
            (guild_id,),
        )
        total_ships, total_pilots, unique_ships = await cur.fetchone()

        cur = await db.execute(
            "SELECT ship_name, SUM(quantity) as total FROM fleet WHERE guild_id=? "
            "GROUP BY ship_name ORDER BY total DESC LIMIT 5",
            (guild_id,),
        )
        top_ships = await cur.fetchall()

        cur = await db.execute(
            "SELECT user_id, SUM(quantity) as total FROM fleet WHERE guild_id=? "
            "GROUP BY user_id ORDER BY total DESC LIMIT 5",
            (guild_id,),
        )
        top_pilots = await cur.fetchall()

        return {
            "total_ships": total_ships,
            "total_pilots": total_pilots,
            "unique_ships": unique_ships,
            "top_ships": top_ships,
            "top_pilots": top_pilots,
        }
