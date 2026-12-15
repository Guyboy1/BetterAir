#!/data/data/com.termux/files/usr/bin/sh
# BetterAir — one-time setup for Termux (Android wall tablet).
# Run from inside the BetterAir folder:  sh setup-termux.sh
set -e

echo "== Installing Python + tools =="
pkg update -y
pkg install -y python wget procps git

echo "== Installing BetterAir dependencies (pure-Python pins, no Rust build needed) =="
# NOTE: never upgrade pip itself on Termux — it's managed by pkg and pip guards against it.
pip install -r requirements-ish.txt

echo "== Installing boot autostart (used by Termux:Boot if installed) =="
mkdir -p ~/.termux/boot
cp start-betterair.sh ~/.termux/boot/start-betterair.sh
chmod +x ~/.termux/boot/start-betterair.sh

echo "== Adding fallback autostart: server starts whenever Termux opens =="
HOOK='# BetterAir autostart (when Termux opens)
if [ -d "$HOME/BetterAir" ] && ! pgrep -f "server.py --port 8080" >/dev/null 2>&1; then
  (sh "$HOME/BetterAir/start-betterair.sh" >/dev/null 2>&1 &)
fi'
for f in "$HOME/.bashrc" "$HOME/.profile"; do
  touch "$f"
  grep -q "BetterAir autostart" "$f" || printf '\n%s\n' "$HOOK" >> "$f"
done

termux-wake-lock || true

echo ""
echo "Setup complete."
echo "Start now:   sh start-betterair.sh"
echo "Then open:   http://<tablet-ip>:8080  on any phone"
echo "Autostart: server starts whenever Termux opens."
echo "Optional: install Termux:Boot (same source as your Termux) for true boot-time autostart."