#!/data/data/com.termux/files/usr/bin/bash
# One-time setup on an Android phone, inside the Termux app.
#   bash setup-android.sh
set -e
APP_DIR="$(cd "$(dirname "$0")" && pwd)"
echo "== Installing Python and the image library (a few minutes) =="
pkg update -y
pkg install -y python python-pillow termux-api
# Optional: iPhone HEIC photos. Fine if this step fails.
pkg install -y libheif >/dev/null 2>&1 && pip install pillow-heif >/dev/null 2>&1 \
  && echo "HEIC support: yes" || echo "HEIC support: not available (JPEG/PNG still work)"

if [ ! -d "$HOME/storage/shared" ]; then
  echo "== Allow Termux to see your photos: tap ALLOW on the next screen =="
  termux-setup-storage
  sleep 4
fi

# Start command:  photos
mkdir -p "$PREFIX/bin"
cat > "$PREFIX/bin/photos" <<EOS
#!/data/data/com.termux/files/usr/bin/bash
termux-wake-lock 2>/dev/null
cd "$APP_DIR" && python photo_app.py "\$@"
EOS
chmod +x "$PREFIX/bin/photos"

# Home-screen shortcut (needs the free Termux:Widget app)
mkdir -p "$HOME/.shortcuts"
cp "$PREFIX/bin/photos" "$HOME/.shortcuts/Photos"
chmod +x "$HOME/.shortcuts/Photos"

echo
echo "Done! Type  photos  and press Enter to start. Chrome opens automatically."
echo "Tip: add the Termux:Widget widget to your home screen for a one-tap 'Photos' button."
