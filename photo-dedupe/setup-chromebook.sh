#!/bin/bash
# One-time setup on a Chromebook, in the Linux terminal ("Terminal" app → penguin).
#   bash setup-chromebook.sh
set -e
APP_DIR="$(cd "$(dirname "$0")" && pwd)"
echo "== Installing Python and the image library =="
sudo apt-get update
sudo apt-get install -y python3 python3-pil python3-venv
python3 -m venv --system-site-packages "$HOME/.photos-venv"
"$HOME/.photos-venv/bin/pip" install -q pillow-heif \
  && echo "HEIC support: yes" || echo "HEIC support: not available (JPEG/PNG still work)"

mkdir -p "$HOME/.local/bin" "$HOME/.local/share/applications"
cat > "$HOME/.local/bin/photos" <<EOS
#!/bin/bash
cd "$APP_DIR" && exec "$HOME/.photos-venv/bin/python" photo_app.py "\$@"
EOS
chmod +x "$HOME/.local/bin/photos"

# An icon in the Chromebook launcher (Linux apps folder)
cat > "$HOME/.local/share/applications/photos-app.desktop" <<EOS
[Desktop Entry]
Type=Application
Name=Photos (viewer & duplicates)
Exec=$HOME/.local/bin/photos
Terminal=true
Icon=image-x-generic
Categories=Graphics;Viewer;
EOS

echo
echo "Done! Open 'Photos (viewer & duplicates)' from the launcher, or type  photos  here."
echo "IMPORTANT: in the Files app, right-click the folders with your photos → 'Share with Linux'."
