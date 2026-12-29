# Star Citizen Fleet Manager — Discord Bot

Track who owns which Star Citizen ships in your Discord server, see who owns
a given ship, and find which ships you have in common with another member.

## Commands

| Command | Who | What it does |
|---|---|---|
| `/addship <ship> [quantity]` | Everyone | Add ship(s) to your own fleet (stacks if you already own one) |
| `/addships [file]` | Everyone | Paste a list of ships, or upload a fleet file, and check the matches before saving |
| `/addshipsmenu [search]` | Everyone | Pick multiple ships from an interactive dropdown instead of typing names |
| `/setship <ship> <quantity>` | Everyone | Set an exact quantity (0 removes it) |
| `/removeship <ship>` | Everyone | Remove a ship from your fleet entirely |
| `/myfleet` | Everyone | Show your own fleet |
| `/fleet <member>` | Everyone | Show another member's fleet |
| `/whohas <ship>` | Everyone | List everyone who owns a given ship |
| `/compare <member>` | Everyone | List ships you and another member both own |
| `/compareall [member]` | Everyone | See who shares the most ships with you (or another member), without picking anyone specific |
| `/fleetstats` | Everyone | Server-wide totals, most-owned ships, biggest fleets |
| `/shipcatalog [search]` | Everyone | Browse/search the ships the bot recognizes |
| `/addshiptype <name>` | Manage Server perm | Add a new ship to the recognized list |
| `/removeshiptype <name>` | Manage Server perm | Remove a ship from the recognized list |

Ship names use Discord's autocomplete, so members pick from a dropdown
instead of typing free text — this keeps `/whohas` and `/compare` reliable
since there's no typo drift between "Connie," "Constellation," etc.

### Adding many ships at once

`/addships` opens a text box. Paste your ships in almost any format:

```
2x Cutlass Black
Carrack
Vulture x2, connie andromeda
```

To import a file instead, attach it to the command's `file` option (1 MB max):

- **StarJump Fleet Viewer** JSON exports
- **Other JSON:** a list of names, or of objects with a `name` and optional `quantity`
- **CSV:** a header row with a `name` or `ship` column and an optional `quantity` column
- **Plain text:** same formats as the text box

The bot corrects typos and common nicknames, asks about anything unclear, and
shows a private preview, including which ships you already have. Nothing is saved until you choose:

- **Add to my fleet** adds the list on top of what you already have.
- **Replace my fleet** makes your fleet match the list exactly. It shows what
  will be removed and asks you to confirm first.

`/addshipsmenu` is still there if you'd rather browse the ship list.

The bot ships with a seed list of ~170 commonly-owned ships and vehicles,
but Star Citizen adds new ships several times a year (IAE, Invictus Launch
Week, Alien Week, DefenseCon...). If a ship is missing, anyone with the
**Manage Server** permission can add it with `/addshiptype`.

---

## Setup on your Raspberry Pi 5

### 1. Create the bot application

1. Go to https://discord.com/developers/applications → **New Application**.
2. Go to the **Bot** tab → **Reset Token** → copy the token (you'll need it below).
3. Under **Privileged Gateway Intents**, enable **Server Members Intent**
   (the bot needs this to show member names properly).
4. Go to **OAuth2 → URL Generator**. Check `bot` and `applications.commands`
   scopes, and under bot permissions check `Send Messages`, `Embed Links`,
   and `Use Slash Commands`. Open the generated URL to invite the bot to
   your server.

### 2. Get the code onto the Pi

Copy this `fleet-bot` folder onto your Pi (via `scp`, a USB drive, git, etc.)
into somewhere like `/home/pi/fleet-bot`.

### 3. Install Python deps

Raspberry Pi OS (Bookworm) ships with Python 3.11+, which is fine. From the
project folder:

```bash
cd ~/fleet-bot
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 4. Configure your token

```bash
cp .env.example .env
nano .env
```

Paste your bot token after `DISCORD_TOKEN=`. While testing, it's also worth
setting `GUILD_ID` to your server's ID (right-click your server icon in
Discord with Developer Mode enabled → Copy Server ID) — this makes slash
commands appear instantly instead of waiting up to an hour for global sync.

### 5. Run it

```bash
source venv/bin/activate
python bot.py
```

You should see `Logged in as <YourBot>. Synced N commands.` in the terminal.
Try `/myfleet` in your server.

### 6. Keep it running 24/7 with systemd

This is the important part for a Pi — you want the bot to survive reboots
and restart itself if it ever crashes.

Create `/etc/systemd/system/fleet-bot.service`:

```ini
[Unit]
Description=Star Citizen Fleet Manager Discord Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=pi
WorkingDirectory=/home/pi/fleet-bot
ExecStart=/home/pi/fleet-bot/venv/bin/python /home/pi/fleet-bot/bot.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

(Adjust the `User`/paths if your username or folder differs.)

Then enable and start it:

```bash
sudo systemctl daemon-reload
sudo systemctl enable fleet-bot
sudo systemctl start fleet-bot
```

Useful commands going forward:

```bash
sudo systemctl status fleet-bot     # check it's running
journalctl -u fleet-bot -f          # live logs
sudo systemctl restart fleet-bot    # restart after you edit bot.py
```

With this, the bot will start automatically every time the Pi boots, and
systemd will restart it if it ever crashes.

---

## Data & backups

Everything lives in a single SQLite file (`fleet.db` by default, in the
project folder). To back it up, just copy that file somewhere safe:

```bash
cp fleet.db fleet.db.backup
```

## Updating the ship list later

Either:
- Use `/addshiptype <name>` / `/removeshiptype <name>` in Discord (no restart
  needed), **or**
- Edit `ships_seed.py` and restart the bot — new entries get added to the
  catalog automatically on startup (existing ones are left untouched).

## Tests

The list and file matching has unit tests that need no Discord token:

```bash
python -m unittest discover tests
```

## Ship names

Ship names follow api.star-citizen.wiki. The bot used shorter names for some
ships before, such as "Hercules C2" for "C2 Hercules Starlifter". The first time
an updated bot starts, it:

1. Saves a copy of the database as `fleet.db.before-ship-merge.bak`.
2. Moves members' ships to the current names. If someone had the same ship
   under both names, the quantities are added together.

Old names still work when typed. `/updatecatalog` also renames ships instead of
adding them twice when the live list uses a different name for one.
