#!/data/data/com.termux/files/usr/bin/sh
# BetterAir launcher — used manually and by Termux:Boot on device boot.
termux-wake-lock
cd "$HOME/BetterAir" || exit 1
# Port 8080: Android blocks ports below 1024 without root.
# Controller API is on this same tablet, so discovery connects via 127.0.0.1:2025.
exec python server.py --port 8080 >> "$HOME/betterair.log" 2>&1