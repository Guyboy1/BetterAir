# BetterAir

A premium, local-first replacement UI for Advantage Air **MyPlace / MyAir** ducted aircon systems. One backend file (`server.py`) + one frontend file (`static/index.html`) — no build step, no CDN, works fully offline on your home network.

- Live control: power, mode (Cool/Heat/Vent/Dry), fan, 1° main target, 0.5° zone targets, airflow zones (5% steps)
- Per-room timers with main-room handoff, system on/off timers
- Routines: scenes (pinnable to Home, local-only option) + automations (temp/time/sunrise/sunset triggers)
- Insights: temperature, room usage, mode/fan, cost and runtime graphs; daily budget with warn/restrict/escalate; editable $/kWh; 6-month history
- Light/dark themes (auto schedule), PWA install, multi-device sync

## Requirements

- Python 3.9+
- An Advantage Air controller on your network (the MyPlace wall tablet serves the API on port **2025**)

## Quick start (Android / Windows / Mac / Linux)

Follow the steps on your server from here: **https://guyboy1.github.io/BetterAir/setup.html**. Ignore the first two steps if your server is not an Android and has a native terminal. 

> For more detailed instructions, look at the instructions below.

> Hosting on the same tablet that manages the MyPlace server is ideal, look at the instructions below.

## Permanent hosting on an Android tablet (Termux)

The ideal host is an always-on Android device on the same Wi-Fi — including the MyPlace wall tablet itself if it runs generic Android with Termux. 

**Two ways to install:**

- **A. Straight from GitHub (recommended, no computer needed):** install Termux on the tablet → open the guided setup page → copy & paste the commands. Done.
- **B. From a computer on your Wi-Fi (offline alternative):** double-click the launcher → open the address it shows on the tablet → copy & paste the commands.

### Option A — install from GitHub (no computer needed)

On the tablet, open the setup page in Chrome:

**https://guyboy1.github.io/BetterAir/setup.html**

It walks through everything in order, with a Copy button for every command:

1. Install **Termux** (GitHub universal APK — full walkthrough below, including every Android permission prompt).
2. Install **Termux:Boot** (recommended — full walkthrough below).
3. Download BetterAir:
   ```sh
   pkg update -y
   pkg install -y git
   cd ~
   git clone https://github.com/Guyboy1/BetterAir.git
   ```
4. One-time setup: `cd ~/BetterAir && sh setup-termux.sh`
5. Start: `sh start-betterair.sh`
6. Open **http://127.0.0.1:8080** on the tablet, or `http://<tablet-ip>:8080` on any phone.

Installed this way, BetterAir **updates itself** — see [Automatic updates](#automatic-updates).

### 1. Install Termux on the tablet

Get the official **universal APK** from GitHub (the Play Store build is outdated — don't use it):

1. On the tablet, open **Chrome** and go to **github.com/termux/termux-app/releases**.
2. Open the latest release, expand **Assets**, and download the file ending in **`_universal.apk`** (e.g. `termux-app_v0.118.x+github-debug_universal.apk`). "Universal" works on every device — don't pick an `arm64`/`armeabi`-only build unless you know your CPU.
3. Chrome will warn *"This type of file can harm your device"* — that's shown for every APK. Tap **Download anyway**.
4. Open the downloaded file (Chrome's download bar, or the Files/Downloads app). Android will say installs from this source aren't allowed:
   - Tap **Settings** on that prompt → turn on **Allow from this source** (for Chrome) → go back → **Install**.
5. **If it doesn't allow the install:**
   - No prompt appeared? Go to **Settings → Apps → Chrome → Install unknown apps** and enable it manually, then open the APK again.
   - Opening from the Files/Downloads app instead? Allow *that* app to install unknown apps when prompted.
   - **"Blocked by Play Protect"** → tap **More details** → **Install anyway**. Play Protect flags all sideloaded apps; Termux from the official GitHub is safe.
   - Still failing? Make sure it's the **universal** APK, the tablet runs Android 7+, and there's free storage. As a last resort, download the APK on a computer and transfer it (USB/LocalSend), then open it from the tablet's Files app.

### 1b. Termux:Boot — autostart on every reboot (optional, recommended)

Without it, the setup script still auto-starts BetterAir whenever Termux opens — so after a reboot you just open Termux once. With Termux:Boot, the server comes up on its own at boot: **install it, open it once, and you're done forever.** Opening it registers it with Android; you never need to touch it again.

1. On the tablet, open **Chrome** → **github.com/termux/termux-boot/releases**.
2. Latest release → **Assets** → download the **`.apk`** (e.g. `termux-boot-app-v0.8.x+github-debug.apk`).
3. Install it with **Android's normal package installer — not inside Termux**. Just tap the downloaded APK (Chrome's download bar or the Files app) and Android installs it like any app: **Download anyway** → open the file → **Settings → Allow from this source** → **Install**. If Play Protect complains: **More details → Install anyway**. APKs are never installed "into" Termux — Termux is only for running commands afterwards.
4. **Open Termux:Boot once.** Its screen is basically empty — that's normal. That single open is what activates it.
5. Give it the same battery treatment: **Settings → Apps → Termux:Boot → Battery → Unrestricted**, so Android doesn't block it at startup.

**Important:** Termux:Boot must come from the **same source as your Termux** (GitHub ↔ GitHub, F-Droid ↔ F-Droid) — add-ons are signature-checked and won't pair across sources.

The setup script (step 4) already places the boot script at `~/.termux/boot/start-betterair.sh`, so there's nothing else to configure. Verify with `ls ~/.termux/boot` — you should see `start-betterair.sh`. To test: reboot the tablet, wait a minute, then open `http://<tablet-ip>:8080` from your phone — the app should come up by itself.

### Option B — transfer from a computer (replaces step 3 above with steps 2–3 below)

### 2. Run the launcher on your computer

In the BetterAir folder, double-click:

- **Mac:** `Start BetterAir Setup.command`
  (First time only: if macOS blocks it, right-click → **Open** → **Open**. Needs Python 3 — if missing, run `xcode-select --install`.)
- **Windows:** `Start BetterAir Setup.bat`
  (Needs Python from python.org — tick **"Add python.exe to PATH"** during install. If Windows SmartScreen warns: **More info → Run anyway**.)

The launcher detects your computer's IP automatically, builds the transfer bundle, starts the setup server, and **prints the address to open** (it also opens it in your computer's browser). Keep the window open.

### 3. Copy the commands on the tablet

On the tablet's browser, open the address the launcher showed — **`http://<computer-ip>:8000/setup.html`**. Every Termux command has a **Copy** button (plus a "Copy all" button for steps 1–3), with your computer's IP filled in automatically. In Termux: long-press → **Paste** → Enter.

Manual alternative (replace with your computer's IP):

```sh
cd ~
curl -O http://<computer-ip>:8000/betterair-transfer.tar.gz
tar xzf betterair-transfer.tar.gz
```

Other transfer options: USB file transfer (`termux-setup-storage`, then copy from `~/storage/downloads`), or LocalSend.

The bundle contains the app only. To migrate existing scenes/automations/settings/history from another host, copy that host's `data/` folder across too (e.g. `tar -czf betterair-data.tar.gz BetterAir/data` on the old host, download + extract it in Termux home before starting the server).

### 4. One-time setup (in Termux)

```sh
cd ~/BetterAir
sh setup-termux.sh
```

Installs Python + dependencies (pure-Python pins from `requirements-ish.txt` — avoids pydantic v2's Rust build, which fails on many Android devices), registers the Termux:Boot script, and adds a shell hook so the server auto-starts whenever Termux opens.

### 5. Start it

```sh
sh start-betterair.sh
```

The terminal looks idle while the server runs (logs: `~/betterair.log`). Swipe from the left edge → **New session** for another prompt.

Open **`http://<tablet-ip>:8080`** on any phone. Port 8080 is used because Android blocks ports below 1024 without root.

### 6. Keep it alive permanently

- Android **Settings → Apps → Termux → Battery → Unrestricted / Don't optimize** (most important step)
- Keep the device plugged in; screen can be off — the wake lock keeps Termux running
- **Termux:Boot** (if installed — see step 1b) starts BetterAir automatically on every reboot; give it Battery → Unrestricted too. Without it, opening Termux once after a reboot starts the server
- Give the host a static IP / DHCP reservation in your router
- **Run only one host at a time** — two servers would double-fire automations and split the logs. Stop the old one: `pkill -f "server.py"`

## Automatic updates

If BetterAir was installed with `git clone` (Option A), it can update itself:

- Every night at **midnight** (tablet local time) it checks GitHub for new commits.
- If there are any, it fast-forwards to the new version and restarts. Open phones reload automatically.
- **It never breaks a working install:** no internet → skips and retries the next night; local changes or diverged history → skips; a failed dependency install → rolls back. Your `data/` folder (scenes, automations, history) is never touched by updates.
- Toggle: app **Settings → Auto-update**. The same row shows the installed version and has a **Check now** button.
- Installs made from the computer transfer bundle aren't git checkouts — they update by re-transferring, or by switching to the GitHub version below.

## Replace a local install with the GitHub version

Already running BetterAir from a computer transfer? Run this in Termux — everything (scenes, automations, settings, history) carries over, and the old folder is kept as a backup until you choose to remove it:

```sh
pkill -f "server.py"
cd ~
mv BetterAir BetterAir-old
pkg install -y git
git clone https://github.com/Guyboy1/BetterAir.git
mv BetterAir-old/data BetterAir/data
cd BetterAir
sh setup-termux.sh
sh start-betterair.sh
```

Open the app and check everything looks right. Only then, optionally remove the backup: `rm -rf ~/BetterAir-old`. From now on the nightly auto-update applies.

## Uninstall

BetterAir is a guest on your system — removing it never affects the MyPlace controller or the original MyPlace app.

1. Stop the server and remove autostart (in Termux):
   ```sh
   pkill -f "server.py"
   rm -f ~/.termux/boot/start-betterair.sh
   sed -i '/# BetterAir autostart/,/^fi$/d' ~/.bashrc ~/.profile
   ```
2. Optional — delete the app and its data. **Back up `~/BetterAir/data` first** if you might want your scenes/automations/history back:
   ```sh
   rm -rf ~/BetterAir
   ```
3. Optional — uninstall the **Termux** and **Termux:Boot** apps via Android **Settings → Apps**.

## Does everything save?

Yes. All state lives in the host's `data/` folder: scenes, automations, room timers, settings, zone colours, and minute-by-minute temperature logs (kept ~6 months, then archived). Every device sees the same shared state live; only the theme is per-device. Automations, timers, budget enforcement and logging run on the host — phones can disconnect freely. The host must stay on for those to run.

## Project layout

```
index.html              # public landing page (GitHub Pages)
setup.html              # guided setup page (GitHub Pages, or served by the launcher)
Start BetterAir Setup.command  # Mac launcher: builds bundle + serves setup page
Start BetterAir Setup.bat      # Windows launcher (same)
.gitignore              # keeps data/ and personal docs out of the repo
server.py               # entire backend (FastAPI): polling, control, automations,
                        # room timers, logging, cost engine, WebSocket push
static/index.html       # entire frontend (no dependencies)
static/sw.js            # service worker (bump version on frontend changes)
static/manifest.json    # PWA manifest + icons
myplace.json            # device snapshot used to seed demo mode
requirements.txt        # normal deps
requirements-ish.txt    # pure-Python pins for Termux/iSH
setup-termux.sh         # one-time Android setup
start-betterair.sh      # launcher (manual + Termux:Boot)
data/                   # all persistent state (created at runtime)
context.md              # full project handoff for AI assistants
```

## Troubleshooting

- **Stale UI after an update:** reload once (force-quit + reopen if installed to Home Screen). The app self-heals afterwards: state pushes carry a build stamp and outdated pages auto-reload.
- **Can't connect:** check the controller IP (MyPlace app settings / router), same Wi-Fi, port 2025. Use manual entry on the connect screen.
- **pydantic build fails on Android:** use `requirements-ish.txt` (the setup script already does).
- **Server dies on Android:** battery optimization is killing Termux — set it to Unrestricted.
- **Stop everything:** `pkill -f "server.py"` and `pkill -f "http.server 8000"`.

## Disclaimer

- BetterAir is an **independent, unofficial project** — not affiliated with, endorsed by, or sponsored by Advantage Air or any other company. "MyPlace", "MyAir" and "Advantage Air" are trademarks of their respective owners, used here only to describe compatibility.
- BetterAir contains **no Advantage Air code, assets or firmware**. It is an original interface that communicates with the local API of a controller you own, for interoperability purposes.
- Provided **"as is", without warranty of any kind**. It controls real air-conditioning hardware — use at your own risk. Cost figures are estimates, not metered consumption.
- Using a third-party interface may affect manufacturer warranty claims; check your warranty terms if that matters to you.

## Notes

- Cost figures are **estimates** from logged runtime/load against typical rated input for the selected unit size — not metered consumption.
- Sensor rooms only ever receive `setTemp`/state commands — never manual damper percentages. Sensor-less rooms are airflow zones (0–100%, 5% steps).
- Browser GPS needs HTTPS; over plain HTTP, location falls back to IP-based or manual lat/lon (default: Brisbane).
