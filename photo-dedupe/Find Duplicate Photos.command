#!/bin/bash
# Double-click this file on your Mac. Drag a folder or drive onto the window when asked.
cd "$(dirname "$0")"
python3 -c "import PIL, imagehash, pillow_heif" 2>/dev/null || python3 -m pip install --user -r requirements.txt
echo
read -r -p "Drag the folder or drive to scan here, then press Return: " FOLDER
FOLDER=$(printf '%s' "$FOLDER" | sed -e 's/ *$//' -e 's/^"//' -e 's/"$//' -e 's/\\\(.\)/\1/g')
python3 dedupe_photos.py "$FOLDER"
echo
read -r -p "Move the duplicates into a '_Duplicates' folder on that drive now? (yes/no): " ANS
if [ "$ANS" = "yes" ]; then
  python3 dedupe_photos.py "$FOLDER" --move-to "$FOLDER/_Duplicates" --yes
fi
read -r -p "Done. Press Return to close."
