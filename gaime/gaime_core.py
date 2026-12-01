"""Shared code for the G'AIM'E lightgun on Batocera: config, device discovery, calibration math, filters.

Ported from the Windows apps (GaimePcBridge / GaimeRetroBat): PerspectiveTransform, GridCalibrationService,
CameraFrameFilter and the edge correction from MainWindow.ApplyEdgeCorrection.
"""
from __future__ import annotations

import glob
import json
import math
import os
import select
import subprocess

import evdev
from evdev import ecodes

VERSION = "2.3"  # see "Versions" in README.md

VENDOR_ID = 0x2E2C
PRODUCT_ID = 0x0631
CONFIG_DIR = "/userdata/system/configs/gaime"
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
PID_PATH = "/var/run/gaime-gun.pid"
RAW_MAX = 10000.0

# Buttons Batocera understands on a gun (configgen/gun.py): left, right, middle, 1..8.
# RetroArch defaults set by configgen: left=trigger, right=offscreen shot/reload, middle=start, 1=select,
# 2=aux_a, 3=aux_b, 4=aux_c.
BUTTON_CODES = {
    "left": ecodes.BTN_LEFT, "right": ecodes.BTN_RIGHT, "middle": ecodes.BTN_MIDDLE,
    "1": ecodes.BTN_1, "2": ecodes.BTN_2, "3": ecodes.BTN_3, "4": ecodes.BTN_4,
    "5": ecodes.BTN_5, "6": ecodes.BTN_6, "7": ecodes.BTN_7, "8": ecodes.BTN_8,
}

DEFAULT_CONFIG = {
    # Output range of the virtual gun. Emulators scale it to their own screen, but the filter works in these
    # units, so keep it close to the real screen resolution (MinCutoff/Beta were tuned in pixels).
    "screen": [1920, 1080],
    # Gun key (from the gun's keyboard interface) -> Batocera gun button name (see BUTTON_CODES) or "none".
    "buttons": {
        "trigger": "left",
        "offscreen_trigger": "right",  # trigger pulled while pointing off the screen (reload); "none" = normal shot
        "KEY_SPACE": "right",           # front-left  -> reload
        "KEY_B": "2",                   # front-right -> pedal / cover (aux_a)
        "KEY_C": "1",                   # rear-left   -> select / coin
        "KEY_Q": "middle",              # rear-right  -> start
    },
    # Hold these together for calibration_hold_s seconds to start the calibration ([] = off).
    # Names: KEY_SPACE / KEY_B / KEY_C / KEY_Q (side buttons), BTN_TOUCH (trigger).
    "calibration_combo": ["KEY_C"],
    "calibration_hold_s": 3.0,
    # Smoothing: set as a level 0..10 on the calibration test screen, which writes "level", "mode",
    # "min_cutoff" and "beta" (see smoothing_params).
    # jump_limit: jump guard (see CameraFrameFilter) as a fraction of the screen width, 0 = off.
    "filter": {"mode": "frames", "min_cutoff": 1.0, "beta": 0.003, "prediction_ms": 0.0, "jump_limit": 0.2},
    # White border around games (Batocera's lightgun border, like for Sinden guns): helps the gun's camera
    # find the screen edge in dark/bright scenes. Set on the calibration test screen.
    "borders": False,
    # Pulling the trigger shakes the gun: a shot uses the aim from trigger_lookback_ms before the pull and the
    # crosshair stays there for trigger_hold_ms (0 / 0 = off).
    "trigger_lookback_ms": 60,
    "trigger_hold_ms": 80,
    # The gun clamps its output to 99..9900: a report at/beyond these values means it lost the screen, so it is
    # treated as off-screen (no move, trigger = offscreen_trigger). [] = off.
    "raw_clamp": [99, 9900],
    # Trigger mode set in the gun over its HID config interface: "single", "auto" (autofire) or null = leave it.
    "gun_mode": None,
    "calibration": None,  # filled by gaime-calibrate
    "edge": {"left": 0, "right": 0, "top": 0, "bottom": 0, "corners": 0, "center": 0},
}


def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            user = json.load(f)
        for key, value in user.items():
            if isinstance(value, dict) and isinstance(cfg.get(key), dict):
                cfg[key].update(value)
            else:
                cfg[key] = value
    except FileNotFoundError:
        cfg["screen"] = detect_screen() or cfg["screen"]
    return cfg


def save_config(cfg: dict) -> None:
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    if os.path.exists(CONFIG_PATH):
        os.replace(CONFIG_PATH, CONFIG_PATH + ".bak")
    os.replace(tmp, CONFIG_PATH)


BORDER_RULE = "/run/udev/rules.d/99-gaime-borders.rules"  # tmpfs: rewritten by the daemon on every start


def set_border_rule(enabled: bool, device_name: str = "GAIME Lightgun*calibrated") -> bool:
    """Tag the virtual gun with ID_INPUT_GUN_NEED_BORDERS=1 (what Batocera's Sinden rule does), so configgen
    draws its white lightgun border in games (device_name is a udev glob: all virtual guns). Takes effect for
    devices created after this call.
    Returns True when the rule changed."""
    rule = (f'SUBSYSTEM=="input", ATTRS{{name}}=="{device_name}", ENV{{ID_INPUT_GUN_NEED_BORDERS}}="1"\n'
            if enabled else None)
    try:
        with open(BORDER_RULE, encoding="utf-8") as f:
            old = f.read()
    except OSError:
        old = None
    if old == rule:
        return False
    if rule:
        os.makedirs(os.path.dirname(BORDER_RULE), exist_ok=True)
        with open(BORDER_RULE, "w", encoding="utf-8") as f:
            f.write(rule)
    else:
        os.remove(BORDER_RULE)
    subprocess.run(["udevadm", "control", "--reload-rules"], check=False)
    return True


def border_width(screen_w: int) -> tuple[int, int]:
    """(white, black outer) border width in pixels, as configgen draws it for controllers.guns.borderssize."""
    size = "medium"
    try:
        with open("/userdata/system/batocera.conf", encoding="utf-8") as f:
            for line in f:
                if line.startswith("controllers.guns.borderssize="):
                    size = line.split("=", 1)[1].strip()
    except OSError:
        pass
    inner, outer = {"thin": (1, 0), "medium": (2, 0), "big": (2, 1)}.get(size, (2, 0))
    return max(1, screen_w * inner // 100), screen_w * outer // 100


def detect_screen() -> list[int] | None:
    """Current mode of the first connected DRM output (first line of 'modes' is the preferred one)."""
    for status in sorted(glob.glob("/sys/class/drm/card*-*/status")):
        try:
            with open(status) as f:
                if f.read().strip() != "connected":
                    continue
            with open(os.path.join(os.path.dirname(status), "modes")) as f:
                w, h = f.readline().strip().split("x")[:2]
            return [int(w), int(h.rstrip("ip"))]
        except (OSError, ValueError):
            continue
    return None


def raw_clamped(raw, clamp) -> bool:
    """True if a raw gun report sits on the gun's own clamp limits (= it lost the screen)."""
    if not clamp:
        return False
    lo, hi = clamp
    return any(v <= lo or v >= hi for v in raw)


# ---- Gun config interface (USB interface 2, HID vendor page 0xFF00, 64-byte reports) -----------------
# Protocol from github.com/mattkanwisher/gaime_mods (FINDINGS.md §6): byte 0 function (5 = system cmd),
# byte 1 data length, byte 2 sub-function (5 = gun mode), bytes 3-5 zero, payload, Modbus CRC-16 LE.
GUN_MODES = {"single": 0, "auto": 1}


def modbus_crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def gun_mode_packet(mode: str) -> bytes:
    body = bytes([5, 1, 5, 0, 0, 0, GUN_MODES[mode]])
    return (body + modbus_crc16(body).to_bytes(2, "little")).ljust(64, b"\0")


def find_config_hidraw(port: str | None = None) -> str | None:
    """/dev/hidrawN of the gun's config interface (USB interface 2), on the given USB port (see usb_port)."""
    base = "/sys/class/hidraw"
    for name in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        dev = os.path.join(base, name, "device")
        if port and os.path.basename(os.path.realpath(os.path.join(dev, "..", ".."))) != port:
            continue
        try:
            with open(os.path.join(dev, "uevent")) as f:
                if f"{VENDOR_ID:08X}:{PRODUCT_ID:08X}" not in f.read().upper():
                    continue
            with open(os.path.join(dev, "..", "bInterfaceNumber")) as f:
                if int(f.read().strip(), 16) == 2:
                    return "/dev/" + name
        except (OSError, ValueError):
            continue
    return None


def set_gun_mode(mode: str, port: str | None = None) -> str:
    """Sends the trigger mode to the gun; returns a short result for the log."""
    path = find_config_hidraw(port)
    if path is None:
        return "config interface not found"
    fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    try:
        os.write(fd, b"\0" + gun_mode_packet(mode))  # report ID 0 + 64 bytes
        r, _, _ = select.select([fd], [], [], 0.5)
        if not r:
            return f"sent to {path}, no reply"
        reply = os.read(fd, 64)
        ok = len(reply) >= 9 and reply[0] == 5 and reply[2] == 5 and \
            modbus_crc16(reply[:7]) == int.from_bytes(reply[7:9], "little")
        return f"{path}: {'ok' if ok else 'bad reply ' + reply[:9].hex(' ')}"
    finally:
        os.close(fd)


def usb_port(dev: evdev.InputDevice) -> str:
    """Linux USB topology name of the gun an evdev node belongs to (e.g. "1-2"): stable per physical port."""
    name = os.path.basename(dev.path)
    usb = os.path.realpath(f"/sys/class/input/{name}/device/device/../..")
    return os.path.basename(usb) if os.path.isdir(usb) else (dev.phys or dev.path).rsplit("/input", 1)[0]


def find_guns() -> list[tuple[str, evdev.InputDevice, evdev.InputDevice | None]]:
    """All connected guns as (usb_port, touch, keyboard), sorted by port.
    Touch = ABS_X/ABS_Y + BTN_TOUCH, keyboard = KEY_SPACE; the two nodes of one gun share the USB port."""
    groups: dict[str, list] = {}
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except OSError:
            continue
        # skip our own virtual guns (py-evdev-uinput) and anything that is not a real USB gun
        if (dev.info.vendor != VENDOR_ID or dev.info.product != PRODUCT_ID
                or dev.info.bustype != ecodes.BUS_USB or (dev.phys or "").startswith("py-evdev-uinput")):
            dev.close()
            continue
        g = groups.setdefault(usb_port(dev), [None, None])
        caps = dev.capabilities()
        if ecodes.EV_ABS in caps and g[0] is None:
            g[0] = dev
        elif ecodes.KEY_SPACE in caps.get(ecodes.EV_KEY, []) and g[1] is None:
            g[1] = dev
        else:
            dev.close()
    guns = []
    for port, (touch, keys) in sorted(groups.items()):
        if touch is None:
            if keys:
                keys.close()
            continue
        guns.append((port, touch, keys))
    return guns


def find_gun() -> tuple[evdev.InputDevice | None, evdev.InputDevice | None]:
    """(touch, keyboard) of the first gun."""
    guns = find_guns()
    for _, t, k in guns[1:]:
        t.close()
        if k:
            k.close()
    return (guns[0][1], guns[0][2]) if guns else (None, None)


# ---- Players (two guns) ---------------------------------------------------------------------------
# config "players" maps a USB port to a player number. Player 1 uses the top-level settings; player N keeps
# its own calibration/smoothing/edge in config "playerN" (missing keys fall back to player 1).
PLAYER_KEYS = ("calibration", "filter", "edge", "trigger_lookback_ms")


def virtual_name(player: int) -> str:
    # Batocera's 99-gun-calibrator.rules tags devices whose name ends with " calibrated" as lightguns
    return "GAIME Lightgun calibrated" if player == 1 else f"GAIME Lightgun P{player} calibrated"


def assign_players(cfg: dict, ports: list[str]) -> tuple[dict, bool]:
    """Player number per connected port; a new port gets the lowest number no connected gun uses."""
    players = dict(cfg.get("players") or {})
    changed = False
    for port in ports:
        if port in players:
            continue
        used = {players[p] for p in ports if p in players}
        n = 1
        while n in used:
            n += 1
        for p in [p for p, v in players.items() if v == n]:
            del players[p]  # that port is not connected: its number goes to this gun
        players[port] = n
        changed = True
    return players, changed


def player_config(cfg: dict, player: int) -> dict:
    if player == 1:
        return cfg
    c = dict(cfg)
    over = cfg.get(f"player{player}") or {}
    for k in PLAYER_KEYS:
        if k in over:
            c[k] = {**cfg[k], **over[k]} if isinstance(cfg.get(k), dict) and isinstance(over[k], dict) else over[k]
    return c


def store_player(cfg: dict, player: int, key: str, value) -> None:
    if player == 1:
        cfg[key] = value
    else:
        cfg.setdefault(f"player{player}", {})[key] = value


# ---- Calibration ----------------------------------------------------------------------------------

def _solve(a: list[list[float]], b: list[float]) -> list[float] | None:
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-12:
            return None
        m[col], m[piv] = m[piv], m[col]
        for r in range(col + 1, n):
            f = m[r][col] / m[col][col]
            for c in range(col, n + 1):
                m[r][c] -= f * m[col][c]
    x = [0.0] * n
    for i in range(n - 1, -1, -1):
        x[i] = (m[i][n] - sum(m[i][j] * x[j] for j in range(i + 1, n))) / m[i][i]
    return x


def homography(src: list[list[float]], dst: list[list[float]]) -> list[float] | None:
    """3x3 homography (9 values, h[8]=1) mapping raw src points to normalized dst points.
    4 points: exact solution. More points: least squares (normal equations)."""
    rows, rhs = [], []
    for (sx, sy), (dx, dy) in zip(src, dst):
        rows.append([sx, sy, 1, 0, 0, 0, -dx * sx, -dx * sy]); rhs.append(dx)
        rows.append([0, 0, 0, sx, sy, 1, -dy * sx, -dy * sy]); rhs.append(dy)
    if len(rows) == 8:
        h = _solve(rows, rhs)
    else:
        ata = [[sum(r[i] * r[j] for r in rows) for j in range(8)] for i in range(8)]
        atb = [sum(r[i] * v for r, v in zip(rows, rhs)) for i in range(8)]
        h = _solve(ata, atb)
    return None if h is None else h + [1.0]


def apply_homography(h: list[float], x: float, y: float) -> tuple[float, float]:
    w = h[6] * x + h[7] * y + h[8]
    if abs(w) < 1e-6:
        w = 1.0
    return (h[0] * x + h[1] * y + h[2]) / w, (h[3] * x + h[4] * y + h[5]) / w


def grid_targets(n: int, margin: float) -> list[tuple[float, float]]:
    """Normalized target positions, row by row, from margin to 1-margin."""
    return [(margin + (1 - 2 * margin) * c / (n - 1), margin + (1 - 2 * margin) * r / (n - 1))
            for r in range(n) for c in range(n)]


def grid_idw(raw_points: list[list[float]], targets: list[tuple[float, float]], x: float, y: float) -> tuple[float, float]:
    """GridCalibrationService.Transform: inverse-distance weighting of the 6 nearest calibration points."""
    cands = []
    for (rx, ry), (tx, ty) in zip(raw_points, targets):
        d = math.hypot(x - rx, y - ry)
        if d < 1:
            return tx, ty
        cands.append((d, tx, ty))
    cands.sort(key=lambda c: c[0])
    near = cands[:6]
    tot = sum(1 / (d * d) for d, _, _ in near)
    return (sum(tx / (d * d) for d, tx, _ in near) / tot, sum(ty / (d * d) for d, _, ty in near) / tot)


class Mapper:
    """Raw gun coordinates (0..10000) -> normalized screen 0..1, using the saved calibration."""

    def __init__(self, cal: dict | None, edge: dict | None = None):
        self.cal = cal or {}
        self.edge = edge or {}
        self.kind = self.cal.get("type")
        self.h = None
        if self.kind == "homography":
            self.h = homography(self.cal["raw"], self.cal["targets"])
        elif self.kind == "grid":
            self.targets = [tuple(t) for t in self.cal["targets"]]
            # the global homography is used outside the grid's hull and as a sanity reference
            self.h = homography(self.cal["raw"], self.cal["targets"])

    def map(self, x: float, y: float) -> tuple[float, float]:
        if self.kind == "grid":
            nx, ny = grid_idw(self.cal["raw"], self.targets, x, y)
        elif self.h is not None:
            nx, ny = apply_homography(self.h, x, y)
        else:  # uncalibrated linear fallback, as on Windows (practical range 100..9900)
            nx, ny = (x - 100.0) / 9800.0, (y - 100.0) / 9800.0
        nx, ny = self._edge(nx, ny)
        return min(max(nx, 0.0), 1.0), min(max(ny, 0.0), 1.0)

    def _edge(self, x: float, y: float) -> tuple[float, float]:
        s = self.edge
        if not self.kind or not any(s.get(k, 0) for k in ("left", "right", "top", "bottom", "corners", "center")):
            return x, y
        lw, rw = max(0.0, 1 - x * 2), max(0.0, x * 2 - 1)
        tw, bw = max(0.0, 1 - y * 2), max(0.0, y * 2 - 1)
        x += lw * s.get("left", 0) / 1000.0 - rw * s.get("right", 0) / 1000.0
        y += tw * s.get("top", 0) / 1000.0 - bw * s.get("bottom", 0) / 1000.0
        corner = max(lw, rw) * max(tw, bw)
        k = 1 + corner * s.get("corners", 0) / 100.0
        x, y = .5 + (x - .5) * k, .5 + (y - .5) * k
        center = max(0.0, 1 - math.hypot(x - .5, y - .5) * 2)
        k = 1 + center * s.get("center", 0) / 100.0
        return .5 + (x - .5) * k, .5 + (y - .5) * k


# ---- Filter ---------------------------------------------------------------------------------------

class _OneEuroAxis:
    DERIV_CUTOFF = 1.0

    def __init__(self):
        self.started = False
        self.value = self.last_ms = self.velocity = 0.0

    @staticmethod
    def _alpha(cutoff: float, dt: float) -> float:
        r = 2 * math.pi * cutoff * dt
        return r / (r + 1)

    def filter(self, v: float, t_ms: float, min_cutoff: float, beta: float) -> float:
        if not self.started:
            self.started, self.value, self.last_ms, self.velocity = True, v, t_ms, 0.0
            return v
        dt = max(0.001, (t_ms - self.last_ms) / 1000.0)
        self.last_ms = t_ms
        self.velocity += self._alpha(self.DERIV_CUTOFF, dt) * ((v - self.value) / dt - self.velocity)
        cutoff = max(0.01, min_cutoff) + max(0.0, beta) * abs(self.velocity)
        self.value += self._alpha(cutoff, dt) * (v - self.value)
        return self.value


SMOOTHING_MAX = 10
SMOOTHING_DEFAULT = 5  # = MinCutoff 1.0 / Beta 0.003, the values tuned on Windows


def smoothing_params(level: int) -> dict:
    """Smoothing level 0..10 -> filter settings. 0 = raw gun reports (no filter at all), 5 = the Windows
    defaults, every 2 levels halve MinCutoff and Beta (steadier aim at rest, more lag on fast moves)."""
    level = int(min(max(level, 0), SMOOTHING_MAX))
    k = 2 ** ((SMOOTHING_DEFAULT - max(level, 1)) / 2)
    return {"level": level, "mode": "frames" if level else "raw",
            "min_cutoff": round(1.0 * k, 4), "beta": round(0.003 * k, 6)}


def smoothing_level(f: dict) -> int:
    """Current level of a 'filter' config section (estimated from MinCutoff when no level was saved)."""
    if f.get("mode", "frames") != "frames":
        return 0
    if "level" in f:
        return int(min(max(f["level"], 1), SMOOTHING_MAX))
    est = SMOOTHING_DEFAULT - 2 * math.log2(max(f.get("min_cutoff", 1.0), 1e-3))
    return int(min(max(round(est), 1), SMOOTHING_MAX))


class CameraFrameFilter:
    """The gun's camera sees the screen ~30x/s, but it reports at 250 Hz, extrapolating between frames.
    Keep only real camera frames (they break the straight-line extrapolation) and smooth them with One Euro.

    Jump guard: when the camera loses the screen edge (black or white picture) it reports positions far away
    in random directions. A frame further than `jump` (output units) from the last good one is held back
    until the next frame confirms it (lands near it); after MAX_REJECTED frames it is taken anyway, so
    a real fast flick only lags ~100 ms."""

    MAX_REJECTED = 3

    def __init__(self, min_cutoff=1.0, beta=0.003, prediction_ms=0.0, jump=0.0):
        self.min_cutoff, self.beta, self.prediction_ms, self.jump = min_cutoff, beta, prediction_ms, jump
        self.reset()

    def reset(self):
        self.x, self.y = _OneEuroAxis(), _OneEuroAxis()
        self.r1 = self.r2 = (0, 0)
        self.count = 0
        self.last_frame_ms = -math.inf
        self.held = (0.0, 0.0)
        self.good_frames = 0
        self.pending: tuple[float, float] | None = None
        self.rejected = 0

    def _accept(self, p: tuple[float, float]) -> bool:
        ok = (self.jump <= 0 or self.good_frames == 0
              or math.dist(p, self.held) <= self.jump
              or (self.pending is not None and math.dist(p, self.pending) <= self.jump / 2)
              or self.rejected >= self.MAX_REJECTED)
        if ok:
            self.good_frames += 1
            self.pending, self.rejected = None, 0
        else:
            self.pending = p
            self.rejected += 1
        return ok

    def _is_frame(self, rx: int, ry: int, t: float) -> bool:
        if self.count < 2:
            return True
        since = t - self.last_frame_ms
        if since < 24:
            return False
        if since > 60:
            return True
        (x1, y1), (x2, y2) = self.r1, self.r2
        ddx = (rx - x1) - (x1 - x2)
        ddy = (ry - y1) - (y1 - y2)
        prev = abs(x1 - x2) + abs(y1 - y2)
        return abs(ddx) + abs(ddy) > max(25, 1.5 * prev)

    def process(self, rx: int, ry: int, screen: tuple[float, float], t_ms: float) -> tuple[float, float]:
        if self._is_frame(rx, ry, t_ms):
            if self._accept(screen):
                self.held = screen
            self.last_frame_ms = t_ms
        self.r2, self.r1 = self.r1, (rx, ry)
        self.count += 1
        x = self.x.filter(self.held[0], t_ms, self.min_cutoff, self.beta)
        y = self.y.filter(self.held[1], t_ms, self.min_cutoff, self.beta)
        ahead = min(max(self.prediction_ms, 0), 60) / 1000.0
        return x + self.x.velocity * ahead, y + self.y.velocity * ahead
