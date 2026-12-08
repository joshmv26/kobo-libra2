#!/bin/bash
# Double-click to open the photo browser / viewer / duplicate finder in your web browser.
# Keep this Terminal window open while you use it; close it to quit.
cd "$(dirname "$0")"
python3 -c "import PIL, imagehash, pillow_heif" 2>/dev/null || python3 -m pip install --user -r requirements.txt
python3 photo_app.py
