#!/usr/bin/env python3
"""G'AIM'E lightgun daemon for Batocera (one or two guns).

Grabs both evdev nodes of every gun (touch digitizer + keyboard) and exposes one virtual absolute mouse per
player: "GAIME Lightgun calibrated" (player 1) and "GAIME Lightgun P2 calibrated" (player 2). Batocera's
/etc/udev/rules.d/99-gun-calibrator.rules tags every device whose name ends with " calibrated" as
ID_INPUT_GUN=1 / ID_INPUT_MOUSE=1, so configgen sets the guns up in emulators.
Players are fixed per USB port (config "players"). Each player has its own calibration and smoothing.

SIGHUP reloads the config. A virtual gun survives unplugging its gun (keeps the mouse index stable).
"""
from __future__ import annotations

import logging
import os
import select
import signal
import subprocess
import sys
import time
from collections import deque

import evdev
from evdev import ecodes

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gaime_core as core  # noqa: E402

log = logging.getLogger("gaime")


class Gun:
    """One player: virtual device, filters and the physical gun attached to it (if any)."""

    def __init__(self, player: int, cfg: dict, borders: bool):
        self.player = player
        self.name = core.virtual_name(player)
        self.w, self.h = cfg["screen"]
        self.borders = borders
        self.ui = self.create_ui()
        self.port = None
        self.touch = self.keys = None
        self.raw = [5000, 5000]
        self.in_range = False
        self.trigger_code = None  # button sent for the trigger press currently held
        self.pressed: dict[int, int] = {}  # output code -> number of sources holding it
        self.held_keys: set[str] = set()     # gun keys currently held (KEY_* names)
        self.combo_since: float | None = None
        self.history: deque = deque()  # (ms, x, y) of recent output positions, for the trigger lookback
        self.freeze_until = 0.0          # ms: keep the crosshair still until then (after a shot)
        self.pos = (self.w // 2, self.h // 2)
        self.apply_config(cfg)

    def create_ui(self):
        ui = evdev.UInput(
            {
                ecodes.EV_KEY: sorted(set(core.BUTTON_CODES.values())),
                ecodes.EV_ABS: [
                    (ecodes.ABS_X, evdev.AbsInfo(0, 0, self.w - 1, 0, 0, 0)),
                    (ecodes.ABS_Y, evdev.AbsInfo(0, 0, self.h - 1, 0, 0, 0)),
                ],
            },
            name=self.name, vendor=core.VENDOR_ID, product=core.PRODUCT_ID, version=self.player,
        )
        log.info("virtual gun %s (%dx%d, borders=%s) at %s", self.name, self.w, self.h, self.borders,
                 ui.device.path)
        return ui

    def recreate_ui(self, borders: bool):
        # udev reads the border rule only when a device appears
        self.release_all()
        self.ui.close()
        self.borders = borders
        self.ui = self.create_ui()

    def apply_config(self, cfg_all: dict):
        cfg = core.player_config(cfg_all, self.player)
        if list(cfg["screen"]) != [self.w, self.h]:
            log.warning("screen size changed in config; restart the service to apply it")
        f = cfg["filter"]
        self.use_frames = f.get("mode", "frames") == "frames"
        self.filter = core.CameraFrameFilter(f.get("min_cutoff", 1.0), f.get("beta", 0.003), f.get("prediction_ms", 0.0),
                                             f.get("jump_limit", 0.2) * self.w)
        self.mapper = core.Mapper(cfg.get("calibration"), cfg.get("edge"))
        b = cfg["buttons"]
        self.btn = {k: core.BUTTON_CODES.get(str(v)) for k, v in b.items()}
        self.combo = set(cfg.get("calibration_combo") or [])
        self.combo_hold_s = float(cfg.get("calibration_hold_s", 3.0))
        self.lookback_ms = float(cfg.get("trigger_lookback_ms", 0) or 0)
        self.trigger_hold_ms = float(cfg.get("trigger_hold_ms", 0) or 0)
        self.clamp = cfg.get("raw_clamp") or []
        self.gun_mode = cfg.get("gun_mode") if cfg.get("gun_mode") in core.GUN_MODES else None
        log.info("P%d config: calibration=%s filter=%s buttons=%s trigger=%g/%g ms clamp=%s gun_mode=%s",
                 self.player, (cfg.get("calibration") or {}).get("type"), f, b, self.lookback_ms,
                 self.trigger_hold_ms, self.clamp, self.gun_mode)

    def send_gun_mode(self):
        if self.gun_mode and self.port:
            try:
                log.info("P%d gun mode %s: %s", self.player, self.gun_mode, core.set_gun_mode(self.gun_mode, self.port))
            except OSError as ex:
                log.warning("P%d gun mode %s: %s", self.player, self.gun_mode, ex)

    # ---- physical gun ----
    def attach(self, port, touch, keys):
        self.port, self.touch, self.keys = port, touch, keys
        for d in self.devices():
            d.grab()
        # BTN_TOOL_PEN (in range) is a held state: read it now, an event only comes when it changes
        self.in_range = ecodes.BTN_TOOL_PEN in touch.active_keys()
        absinfo = dict(touch.capabilities(absinfo=True).get(ecodes.EV_ABS, []))
        if ecodes.ABS_X in absinfo and ecodes.ABS_Y in absinfo:
            self.raw = [absinfo[ecodes.ABS_X].value, absinfo[ecodes.ABS_Y].value]
        log.info("P%d: grabbed gun on USB port %s (%s)", self.player, port, ", ".join(d.path for d in self.devices()))
        self.send_gun_mode()

    def detach(self):
        for d in self.devices():
            try:
                d.ungrab()
            except OSError:
                pass
            d.close()
        self.port = self.touch = self.keys = None
        self.release_all()

    def devices(self):
        return [d for d in (self.touch, self.keys) if d is not None]

    def on_screen(self) -> bool:
        return self.in_range and not core.raw_clamped(self.raw, self.clamp)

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
        now = time.monotonic() * 1000.0
        rx, ry = self.raw
        nx, ny = self.mapper.map(rx, ry)
        sx, sy = nx * (self.w - 1), ny * (self.h - 1)
        if self.use_frames:
            sx, sy = self.filter.process(rx, ry, (sx, sy), now)
        x, y = int(round(min(max(sx, 0), self.w - 1))), int(round(min(max(sy, 0), self.h - 1)))
        self.history.append((now, x, y))
        while self.history and now - self.history[0][0] > max(self.lookback_ms, 0) + 200:
            self.history.popleft()
        if now >= self.freeze_until:
            self.write_pos(x, y)

    def write_pos(self, x, y):
        self.pos = (x, y)
        self.ui.write(ecodes.EV_ABS, ecodes.ABS_X, x)
        self.ui.write(ecodes.EV_ABS, ecodes.ABS_Y, y)

    def aim_before_shot(self, now):
        """Crosshair position from lookback_ms ago (the trigger pull shakes the gun)."""
        old = [(x, y) for t, x, y in self.history if now - t >= self.lookback_ms]
        return old[-1] if old else (self.history[0][1:] if self.history else self.pos)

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
                        onscreen = self.on_screen()
                        self.trigger_code = off if (not onscreen and off is not None) else self.btn.get("trigger")
                        if onscreen and self.lookback_ms > 0:
                            now = time.monotonic() * 1000.0
                            self.write_pos(*self.aim_before_shot(now))
                            self.freeze_until = now + self.trigger_hold_ms
                        self.press(self.trigger_code, 1)
                    elif self.trigger_code is not None:
                        self.press(self.trigger_code, 0)
                        self.trigger_code = None
            elif e.type == ecodes.EV_SYN and e.code == ecodes.SYN_REPORT:
                if moved and self.in_range:
                    if core.raw_clamped(self.raw, self.clamp):
                        self.filter.reset()  # the gun lost the screen: keep the last good position
                    else:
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

    def combo_done(self) -> bool:
        return self.combo_since is not None and time.monotonic() - self.combo_since >= self.combo_hold_s

    def release_all(self):
        for code, n in list(self.pressed.items()):
            if n:
                self.ui.write(ecodes.EV_KEY, code, 0)
        self.pressed.clear()
        self.held_keys.clear()
        self.combo_since = None
        self.trigger_code = None
        self.ui.syn()


class Daemon:
    def __init__(self):
        self.reload = False
        self.cfg = core.load_config()
        self.borders = bool(self.cfg.get("borders"))
        self.set_borders()
        self.guns: dict[int, Gun] = {}
        self.attached: dict[str, int] = {}  # USB port -> player
        self.input_nodes = None             # /dev/input listing at the last scan
        self.gun(1)                          # player 1 always exists (stable mouse index)

    def gun(self, player: int) -> Gun:
        if player not in self.guns:
            self.guns[player] = Gun(player, self.cfg, self.borders)
        return self.guns[player]

    def set_borders(self) -> bool:
        try:
            return core.set_border_rule(self.borders)
        except OSError as ex:
            log.error("cannot write %s: %s", core.BORDER_RULE, ex)
            return False

    def reload_config(self):
        self.cfg = core.load_config()
        borders = bool(self.cfg.get("borders"))
        if borders != self.borders:
            self.borders = borders
            if self.set_borders():
                for g in self.guns.values():
                    g.recreate_ui(borders)
        for g in self.guns.values():
            g.apply_config(self.cfg)
            g.send_gun_mode()

    def scan(self):
        """Attach guns that are not attached yet (only when /dev/input changed)."""
        try:
            nodes = sorted(os.listdir("/dev/input"))
        except OSError:
            nodes = []
        if nodes == self.input_nodes:
            return
        self.input_nodes = nodes
        found = core.find_guns()
        players, changed = core.assign_players(self.cfg, [p for p, _, _ in found])
        if changed:
            cfg = core.load_config()
            cfg["players"] = players
            core.save_config(cfg)
            self.cfg["players"] = players
            log.info("players: %s", players)
        for port, touch, keys in found:
            if port in self.attached:
                touch.close()
                if keys:
                    keys.close()
                continue
            g = self.gun(players[port])
            if g.port is not None:  # player number taken by a gun that is still attached
                log.warning("USB port %s: player %d already in use", port, g.player)
                touch.close()
                if keys:
                    keys.close()
                continue
            try:
                g.attach(port, touch, keys)
                self.attached[port] = g.player
            except OSError as ex:
                log.warning("cannot grab gun on %s: %s", port, ex)
                g.detach()

    def drop(self, g: Gun, why):
        log.warning("P%d: gun on %s lost: %s", g.player, g.port, why)
        self.attached.pop(g.port, None)
        g.detach()
        self.input_nodes = None  # rescan

    def detach_all(self):
        for g in self.guns.values():
            if g.port is not None:
                self.attached.pop(g.port, None)
                g.detach()
        self.input_nodes = None

    def calibrate(self, g: Gun):
        """Hand the guns to the fullscreen calibration tool, then reload the new calibration."""
        port, player = g.port, g.player
        log.info("P%d: calibration combo held: starting calibration", player)
        self.detach_all()
        calib = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gaime_calibrate.py")
        try:
            with open("/userdata/system/logs/gaime-calibrate.log", "a") as out:
                rc = subprocess.call([sys.executable, calib, "--port", port, "--player", str(player)],
                                     stdout=out, stderr=subprocess.STDOUT)
            log.info("P%d: calibration finished (rc=%s)", player, rc)
        except OSError as ex:
            log.error("calibration failed: %s", ex)
        self.reload_config()

    def run(self, running):
        while running[0]:
            if self.reload:
                self.reload = False
                self.reload_config()
            self.scan()
            devs = {}
            for g in self.guns.values():
                if g.touch is not None:
                    devs[g.touch.fd] = (g, g.touch, g.on_touch)
                if g.keys is not None:
                    devs[g.keys.fd] = (g, g.keys, g.on_keys)
            combo = any(g.combo_since for g in self.guns.values())
            try:
                r, _, _ = select.select(list(devs), [], [], 0.2 if combo else 1.0)
            except InterruptedError:
                continue
            for fd in r:
                g, d, handler = devs[fd]
                if d is not g.touch and d is not g.keys:
                    continue  # dropped earlier in this round
                try:
                    handler(list(d.read()))
                except OSError as ex:  # unplugged
                    self.drop(g, ex)
            for g in list(self.guns.values()):
                if g.port is not None and g.combo_done():
                    self.calibrate(g)
                    break

    def close(self):
        self.detach_all()
        for g in self.guns.values():
            g.release_all()
            g.ui.close()


def run():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.info("G'AIM'E lightgun daemon v%s", core.VERSION)
    with open(core.PID_PATH, "w") as f:
        f.write(str(os.getpid()))
    daemon = Daemon()
    signal.signal(signal.SIGHUP, lambda *_: setattr(daemon, "reload", True))
    running = [True]
    signal.signal(signal.SIGTERM, lambda *_: running.__setitem__(0, False))
    try:
        daemon.run(running)
    finally:
        daemon.close()
        try:
            os.remove(core.PID_PATH)
        except OSError:
            pass


if __name__ == "__main__":
    run()
