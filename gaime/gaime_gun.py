#!/usr/bin/env python3
"""G'AIM'E lightgun daemon for Batocera.

Grabs both evdev nodes of the gun (touch digitizer + keyboard) and exposes one virtual absolute mouse named
"GAIME Lightgun calibrated". Batocera's /etc/udev/rules.d/99-gun-calibrator.rules tags every device whose name
ends with " calibrated" as ID_INPUT_GUN=1 / ID_INPUT_MOUSE=1, so configgen sets the gun up in emulators.

SIGHUP reloads the config. The virtual device survives unplugging the gun (keeps the mouse index stable).
"""
from __future__ import annotations

import logging
import os
import select
import signal
import subprocess
import sys
import time

import evdev
from evdev import ecodes

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gaime_core as core  # noqa: E402

VIRTUAL_NAME = "GAIME Lightgun calibrated"
log = logging.getLogger("gaime")


class Gun:
    def __init__(self):
        self.reload = False
        self.cfg = core.load_config()
        self.w, self.h = self.cfg["screen"]
        self.borders = bool(self.cfg.get("borders"))
        self.set_borders()
        self.ui = self.create_ui()
        self.apply_config()
        self.raw = [5000, 5000]
        self.in_range = False
        self.trigger_code = None  # button sent for the trigger press currently held
        self.pressed: dict[int, int] = {}  # output code -> number of sources holding it
        self.held_keys: set[str] = set()     # gun keys currently held (KEY_* names)
        self.combo_since: float | None = None

    def create_ui(self):
        ui = evdev.UInput(
            {
                ecodes.EV_KEY: sorted(set(core.BUTTON_CODES.values())),
                ecodes.EV_ABS: [
                    (ecodes.ABS_X, evdev.AbsInfo(0, 0, self.w - 1, 0, 0, 0)),
                    (ecodes.ABS_Y, evdev.AbsInfo(0, 0, self.h - 1, 0, 0, 0)),
                ],
            },
            name=VIRTUAL_NAME, vendor=core.VENDOR_ID, product=core.PRODUCT_ID, version=1,
        )
        log.info("virtual gun %s (%dx%d, borders=%s) at %s", VIRTUAL_NAME, self.w, self.h, self.borders,
                 ui.device.path)
        return ui

    def set_borders(self) -> bool:
        try:
            return core.set_border_rule(self.borders, VIRTUAL_NAME)
        except OSError as ex:
            log.error("cannot write %s: %s", core.BORDER_RULE, ex)
            return False

    def apply_config(self):
        cfg = self.cfg
        if list(cfg["screen"]) != [self.w, self.h]:
            log.warning("screen size changed in config; restart the service to apply it")
        if bool(cfg.get("borders")) != self.borders:
            # udev reads the rule only when a device appears: recreate the virtual gun
            self.borders = bool(cfg.get("borders"))
            if self.set_borders():
                self.release_all()
                self.ui.close()
                self.ui = self.create_ui()
        f = cfg["filter"]
        self.use_frames = f.get("mode", "frames") == "frames"
        self.filter = core.CameraFrameFilter(f.get("min_cutoff", 1.0), f.get("beta", 0.003), f.get("prediction_ms", 0.0),
                                             f.get("jump_limit", 0.2) * self.w)
        self.mapper = core.Mapper(cfg.get("calibration"), cfg.get("edge"))
        b = cfg["buttons"]
        self.btn = {k: core.BUTTON_CODES.get(str(v)) for k, v in b.items()}
        self.combo = set(cfg.get("calibration_combo") or [])
        self.combo_hold_s = float(cfg.get("calibration_hold_s", 3.0))
        log.info("config: calibration=%s filter=%s buttons=%s borders=%s",
                 (cfg.get("calibration") or {}).get("type"), f, b, self.borders)

    def reload_config(self):
        self.cfg = core.load_config()
        self.apply_config()

    # ---- output ----
    def press(self, code, value):
        if code is None:
            return
        n = self.pressed.get(code, 0) + (1 if value else -1)
        n = max(n, 0)
        self.pressed[code] = n
        if (n == 1 and value) or (n == 0 and not value):
            self.ui.write(ecodes.EV_KEY, code, 1 if value else 0)

    def move(self):
        rx, ry = self.raw
        nx, ny = self.mapper.map(rx, ry)
        sx, sy = nx * (self.w - 1), ny * (self.h - 1)
        if self.use_frames:
            sx, sy = self.filter.process(rx, ry, (sx, sy), time.monotonic() * 1000.0)
        self.ui.write(ecodes.EV_ABS, ecodes.ABS_X, int(round(min(max(sx, 0), self.w - 1))))
        self.ui.write(ecodes.EV_ABS, ecodes.ABS_Y, int(round(min(max(sy, 0), self.h - 1))))

    # ---- input ----
    def on_touch(self, events):
        moved = False
        for e in events:
            if e.type == ecodes.EV_ABS:
                if e.code == ecodes.ABS_X:
                    self.raw[0] = e.value; moved = True
                elif e.code == ecodes.ABS_Y:
                    self.raw[1] = e.value; moved = True
            elif e.type == ecodes.EV_KEY:
                if e.code == ecodes.BTN_TOOL_PEN:
                    self.in_range = bool(e.value)
                    if not self.in_range:
                        self.filter.reset()
                elif e.code == ecodes.BTN_TOUCH:
                    self.hold("BTN_TOUCH", e.value)
                    if e.value:
                        off = self.btn.get("offscreen_trigger")
                        self.trigger_code = off if (not self.in_range and off is not None) else self.btn.get("trigger")
                        self.press(self.trigger_code, 1)
                    elif self.trigger_code is not None:
                        self.press(self.trigger_code, 0)
                        self.trigger_code = None
            elif e.type == ecodes.EV_SYN and e.code == ecodes.SYN_REPORT:
                if moved and self.in_range:
                    self.move()
                moved = False
                self.ui.syn()

    def on_keys(self, events):
        for e in events:
            if e.type == ecodes.EV_KEY and e.value in (0, 1):
                name = ecodes.KEY.get(e.code)
                if isinstance(name, list):
                    name = name[0]
                self.press(self.btn.get(name), e.value)
                self.hold(name, e.value)
            elif e.type == ecodes.EV_SYN and e.code == ecodes.SYN_REPORT:
                self.ui.syn()

    def hold(self, name, value):
        """Track held gun keys (KEY_* names, BTN_TOUCH = trigger) for the calibration combo."""
        (self.held_keys.add if value else self.held_keys.discard)(name)
        if self.combo and self.combo <= self.held_keys:
            if self.combo_since is None:
                self.combo_since = time.monotonic()
        else:
            self.combo_since = None

    def release_all(self):
        for code, n in list(self.pressed.items()):
            if n:
                self.ui.write(ecodes.EV_KEY, code, 0)
        self.pressed.clear()
        self.held_keys.clear()
        self.combo_since = None
        self.trigger_code = None
        self.ui.syn()


def run_calibration(gun):
    """Hand the gun to the fullscreen calibration tool, then reload the new calibration."""
    gun.release_all()
    log.info("calibration combo held: starting calibration")
    calib = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gaime_calibrate.py")
    try:
        with open("/userdata/system/logs/gaime-calibrate.log", "a") as out:
            rc = subprocess.call([sys.executable, calib], stdout=out, stderr=subprocess.STDOUT)
        log.info("calibration finished (rc=%s)", rc)
    except OSError as ex:
        log.error("calibration failed: %s", ex)
    gun.reload_config()


def run():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with open(core.PID_PATH, "w") as f:
        f.write(str(os.getpid()))
    gun = Gun()
    signal.signal(signal.SIGHUP, lambda *_: setattr(gun, "reload", True))
    running = [True]
    signal.signal(signal.SIGTERM, lambda *_: running.__setitem__(0, False))
    while running[0]:
        touch, keys = core.find_gun()
        if touch is None:
            if keys:
                keys.close()
            time.sleep(2)
            continue
        devs = [d for d in (touch, keys) if d is not None]
        calibrate = False
        try:
            for d in devs:
                d.grab()
            log.info("grabbed %s", ", ".join(d.path for d in devs))
            # BTN_TOOL_PEN (in range) is a held state: read it now, an event only comes when it changes
            gun.in_range = ecodes.BTN_TOOL_PEN in touch.active_keys()
            absinfo = dict(touch.capabilities(absinfo=True).get(ecodes.EV_ABS, []))
            if ecodes.ABS_X in absinfo and ecodes.ABS_Y in absinfo:
                gun.raw = [absinfo[ecodes.ABS_X].value, absinfo[ecodes.ABS_Y].value]
            while running[0]:
                if gun.reload:
                    gun.reload = False
                    gun.reload_config()
                r, _, _ = select.select(devs, [], [], 0.2 if gun.combo_since else 1.0)
                for d in r:
                    evs = list(d.read())
                    (gun.on_touch if d is touch else gun.on_keys)(evs)
                if gun.combo_since and time.monotonic() - gun.combo_since >= gun.combo_hold_s:
                    calibrate = True
                    break
        except OSError as ex:  # unplugged
            log.warning("gun lost: %s", ex)
            gun.release_all()
        finally:
            for d in devs:
                try:
                    d.ungrab()
                except OSError:
                    pass
                d.close()
        if calibrate:
            run_calibration(gun)
    gun.release_all()
    gun.ui.close()
    try:
        os.remove(core.PID_PATH)
    except OSError:
        pass


if __name__ == "__main__":
    run()
