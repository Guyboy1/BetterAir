#!/bin/bash
# BetterAir — one-click tablet setup server (macOS)
# Double-click this file. It builds the transfer bundle, serves the setup page,
# and prints the address to open on your Android tablet's browser.
cd "$(dirname "$0")" || exit 1
clear 2>/dev/null || true
echo "============================================================"
echo "  BetterAir — tablet setup server"
echo "============================================================"
echo

# --- Python check -----------------------------------------------------------
if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: python3 not found."
  echo "Install it with:  xcode-select --install"
  echo "(or download from https://www.python.org/downloads/), then run this again."
  read -r -p "Press Enter to close..." _
  exit 1
fi

# --- Detect this Mac's LAN IP (no hardcoded addresses) -----------------------
IP="$(ipconfig getifaddr en0 2>/dev/null)"
[ -z "$IP" ] && IP="$(ipconfig getifaddr en1 2>/dev/null)"
if [ -z "$IP" ]; then
  IP="$(python3 -c "import socket;s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.connect(('8.8.8.8',80));print(s.getsockname()[0]);s.close()" 2>/dev/null)"
fi
[ -z "$IP" ] && IP="localhost"

# --- Rebuild the transfer bundle (app only; personal data stays out) ---------
echo "Building transfer bundle..."
(
  cd .. && tar --no-xattrs -czf BetterAir/betterair-transfer.tar.gz \
    BetterAir/server.py \
    BetterAir/static \
    BetterAir/myplace.json \
    BetterAir/requirements.txt \
    BetterAir/requirements-ish.txt \
    BetterAir/README.md \
    BetterAir/setup-termux.sh \
    BetterAir/start-betterair.sh \
    BetterAir/scan-inverters.py \
    BetterAir/setup.html
) || { echo "ERROR: could not build bundle (is 'tar' available?)"; read -r -p "Press Enter to close..." _; exit 1; }

# --- Stop any previous transfer server, then start fresh ---------------------
pkill -f "http.server 8000" 2>/dev/null
sleep 1

echo
echo "============================================================"
echo "  On the tablet's browser, open:"
echo
echo "      http://$IP:8000/setup.html"
echo
echo "  Then tap Copy on each command and paste into Termux."
echo "============================================================"
echo
echo "  Keep this window open while you set up the tablet."
echo "  Close it (or press Ctrl-C) to stop the setup server."
echo

open "http://$IP:8000/setup.html" 2>/dev/null
trap 'echo; echo "Setup server stopped."; exit 0' INT TERM
python3 -m http.server 8000 --bind 0.0.0.0