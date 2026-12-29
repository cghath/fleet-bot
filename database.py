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
"""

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
    """Insert seed ships into the catalog, ignoring ones that already exist."""
    async with aiosqlite.connect(db_path) as db:
        await db.executemany(
            "INSERT OR IGNORE INTO ship_catalog (name, manufacturer) VALUES (?, ?)",
            ships,
        )
        await db.commit()


# ---------- Catalog management ----------

async def catalog_add(db_path: str, name: str, manufacturer: str = "Unknown") -> bool:
    """Add a new ship to the catalog. Returns False if it already existed."""
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            "SELECT 1 FROM ship_catalog WHERE name = ? COLLATE NOCASE", (name,)
        )
        if await cur.fetchone():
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
    """Return the canonical-cased catalog name matching `name`, or None."""
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute(
            "SELECT name FROM ship_catalog WHERE name = ? COLLATE NOCASE", (name,)
        )
        row = await cur.fetchone()
        return row[0] if row else None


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
