#!/bin/bash
# Make the board's on-screen font: a WOFF2 copy of the pinned Noto Sans TTF with the same tables and outlines.
# PNG export and label metrics keep reading the TTF (and its sha256) from the board service assets.
set -euo pipefail
cd "$(dirname "$0")/.."
fonts=../services/board/src/nm_svc_board/assets/fonts
uvx --from 'fonttools[woff]==4.60.1' --with 'brotli==1.2.0' python -c '
import sys
from fontTools.ttLib import woff2
woff2.compress(sys.argv[1], sys.argv[2])
' "$fonts/NotoSans-Regular-v2.015.ttf" src/assets/fonts/NotoSans-Regular-v2.015.woff2
cp "$fonts/OFL.txt" src/assets/fonts/NotoSans-OFL.txt
