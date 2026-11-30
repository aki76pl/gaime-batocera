#!/bin/sh
# Dev helper (run from the folder with gaime/): stop the daemon, calibrate, start the daemon again.
cd "$(dirname "$0")"
[ -f /var/run/gaime-gun.pid ] && kill "$(cat /var/run/gaime-gun.pid)" 2>/dev/null
for p in $(pgrep -f "python3 .*gaime_calibrate"); do kill "$p"; done
sleep 1
python3 gaime_calibrate.py "$@" 2>&1 | grep -v xkbcommon > /tmp/gaime-cal.log
grep -E "^(exit|point|saved|cancelled)" /tmp/gaime-cal.log
nohup python3 gaime_gun.py >/tmp/gaime-gun.log 2>&1 &
sleep 2
tail -1 /tmp/gaime-gun.log
