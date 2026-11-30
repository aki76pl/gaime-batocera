#!/bin/sh
# Install the G'AIM'E lightgun support into /userdata (survives Batocera updates, no overlay changes).
# Run on Batocera from the repository folder:  sh install.sh
set -e
SRC=$(cd "$(dirname "$0")" && pwd)
mkdir -p /userdata/system/gaime /userdata/system/services /userdata/system/logs /userdata/roms/ports
cp "$SRC/gaime/gaime_core.py" "$SRC/gaime/gaime_gun.py" "$SRC/gaime/gaime_calibrate.py" /userdata/system/gaime/
cp "$SRC/services/gaime" /userdata/system/services/gaime
cp "$SRC/ports/GAIME Kalibracja.sh" "$SRC/ports/GAIME Wygladzanie.sh" /userdata/roms/ports/
chmod +x /userdata/system/services/gaime /userdata/roms/ports/GAIME*.sh /userdata/system/gaime/*.py
batocera-services enable gaime
/userdata/system/services/gaime restart
echo "Installed. Calibrate from Ports > 'GAIME Kalibracja' (or run the script over SSH)."
