#!/bin/sh
# Batocera Ports entry: calibrate the G'AIM'E lightgun. Stops the daemon (it grabs the gun), runs the
# fullscreen calibration, then starts the daemon again with the new calibration.
SVC=/userdata/system/services/gaime
"$SVC" stop
python3 /userdata/system/gaime/gaime_calibrate.py "$@" >>/userdata/system/logs/gaime-calibrate.log 2>&1
"$SVC" start
