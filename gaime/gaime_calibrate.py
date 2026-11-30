#!/usr/bin/env python3
"""Fullscreen calibration for the G'AIM'E lightgun on Batocera (pygame on labwc Wayland, or Xorg on Batocera 38).

Aim at each target and pull the trigger. 3x3 targets by default (least-squares homography), --points 4 for
the 4 corners only, --grid 3|4 for the Windows-style inverse-distance grid.
Gun buttons: trigger = record point, B = back one point, Q = cancel.
Test screen: trigger = test shot, C = more smoothing, B = less smoothing (level 0..10, live), Space = save,
shot at the "white border" box = border on/off (shown here, drawn by Batocera in games), shot off the
screen = calibrate again, Q = cancel. --smoothing opens the test screen with the saved calibration
(then only smoothing and border are saved).
The daemon must be stopped while this runs (it grabs the gun); the ports launcher handles that.
"""
from __future__ import annotations

import argparse
import os
import statistics
import sys
import time

os.environ.setdefault("XDG_RUNTIME_DIR", "/var/run")
if os.path.exists(os.path.join(os.environ["XDG_RUNTIME_DIR"], os.environ.get("WAYLAND_DISPLAY", "wayland-0"))):
    # Batocera 41+: labwc (Wayland)
    os.environ.setdefault("WAYLAND_DISPLAY", "wayland-0")
    os.environ.setdefault("SDL_VIDEODRIVER", "wayland")
else:
    # older Batocera (e.g. 38 on x86): Xorg + openbox
    os.environ.setdefault("DISPLAY", ":0")
    os.environ.setdefault("SDL_VIDEODRIVER", "x11")

import pygame  # noqa: E402
from evdev import ecodes  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gaime_core as core  # noqa: E402

MARGIN = 0.10
SAMPLE_MS = 200


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--points", type=int, choices=(4, 9), default=9)
    ap.add_argument("--grid", type=int, choices=(3, 4), default=0)
    ap.add_argument("--timeout", type=float, default=300, help="give up after this many seconds")
    ap.add_argument("--smoothing", action="store_true", help="skip calibration, only adjust smoothing")
    args = ap.parse_args()

    touch, keys = core.find_gun()
    if touch is None:
        print("G'AIM'E not found", file=sys.stderr)
        return 2
    devs = [d for d in (touch, keys) if d is not None]
    for d in devs:
        d.grab()

    if args.grid:
        targets = core.grid_targets(args.grid, 0.04)
    elif args.points == 4:
        targets = [(MARGIN, MARGIN), (1 - MARGIN, MARGIN), (1 - MARGIN, 1 - MARGIN), (MARGIN, 1 - MARGIN)]
    else:
        targets = core.grid_targets(3, MARGIN)

    pygame.init()
    screen = pygame.display.set_mode((0, 0), pygame.FULLSCREEN)
    pygame.mouse.set_visible(False)
    W, H = screen.get_size()
    font = pygame.font.Font(None, max(28, H // 22))
    small = pygame.font.Font(None, max(22, H // 34))
    clock = pygame.time.Clock()

    cfg = core.load_config()
    raw = [5000, 5000]
    # BTN_TOOL_PEN (in range) is a held state: read it now, an event only comes when it changes
    in_range = ecodes.BTN_TOOL_PEN in touch.active_keys()
    samples: list[tuple[float, int, int]] = []
    points: list[tuple[float, float]] = []
    mapper = None
    level = core.smoothing_level(cfg["filter"])
    prediction_ms = cfg["filter"].get("prediction_ms", 0.0)
    jump = cfg["filter"].get("jump_limit", 0.2) * W
    borders = bool(cfg.get("borders"))
    border_white, border_black = core.border_width(W)
    toggle_box = pygame.Rect(W // 2 - W // 7, int(H * 0.76), 2 * (W // 7), H // 11)

    def make_filter():
        p = core.smoothing_params(level)
        return core.CameraFrameFilter(p["min_cutoff"], p["beta"], prediction_ms, jump), p["mode"] == "frames"

    def draw_border():
        if borders:
            pygame.draw.rect(screen, (255, 255, 255), screen.get_rect().inflate(-2 * border_black, -2 * border_black),
                             border_white)

    filt, use_filter = make_filter()
    hits: list[tuple[int, int]] = []
    message = ""
    result = None
    saved = False
    new_calibration = True
    default_targets = targets
    if args.smoothing and (cfg.get("calibration") or {}).get("raw"):
        # start on the test screen with the saved calibration
        new_calibration = False
        targets = [tuple(t) for t in cfg["calibration"]["targets"]]
        points = [tuple(p) for p in cfg["calibration"]["raw"]]
        mapper = core.Mapper(cfg["calibration"], cfg.get("edge"))
    start = time.monotonic()

    def build_cal():
        if args.grid:
            return {"type": "grid", "raw": [list(p) for p in points], "targets": [list(t) for t in targets]}
        return {"type": "homography", "raw": [list(p) for p in points], "targets": [list(t) for t in targets]}

    def crosshair(x, y, color, r=None):
        r = r or max(18, H // 30)
        pygame.draw.circle(screen, color, (x, y), r, 3)
        pygame.draw.line(screen, color, (x - 2 * r, y), (x + 2 * r, y), 3)
        pygame.draw.line(screen, color, (x, y - 2 * r), (x, y + 2 * r), 3)

    def text(f, s, y, color=(230, 230, 230)):
        img = f.render(s, True, color)
        screen.blit(img, img.get_rect(center=(W // 2, y)))

    running = True
    while running and time.monotonic() - start < args.timeout:
        for ev in pygame.event.get():
            if ev.type == pygame.QUIT or (ev.type == pygame.KEYDOWN and ev.key == pygame.K_ESCAPE):
                print("exit: pygame", pygame.event.event_name(ev.type), flush=True)
                running = False
        now = time.monotonic() * 1000.0
        trigger = back = cancel = save = more = False
        for d in devs:
            try:
                for e in d.read():
                    if e.type == ecodes.EV_ABS and e.code in (ecodes.ABS_X, ecodes.ABS_Y):
                        raw[e.code] = e.value
                    elif e.type == ecodes.EV_KEY:
                        if True:
                            print(f"key {ecodes.bytype[e.type].get(e.code, e.code)}={e.value} points={len(points)}", flush=True)
                        if e.code == ecodes.BTN_TOOL_PEN:
                            in_range = bool(e.value)
                        elif e.code == ecodes.BTN_TOUCH and e.value == 1:
                            trigger = True
                        elif e.code == ecodes.KEY_B and e.value == 1:
                            back = True
                        elif e.code == ecodes.KEY_Q and e.value == 1:
                            cancel = True
                        elif e.code == ecodes.KEY_SPACE and e.value == 1:
                            save = True
                        elif e.code == ecodes.KEY_C and e.value == 1:
                            more = True
                    elif e.type == ecodes.EV_SYN and in_range:
                        samples.append((now, raw[0], raw[1]))
            except BlockingIOError:
                pass
        samples = [s for s in samples if now - s[0] <= SAMPLE_MS]
        if cancel:
            print("exit: Q pressed", flush=True)
            break

        screen.fill((12, 12, 18))
        draw_border()  # calibrate and test with the same picture edge the gun will see in games
        if len(points) < len(targets):
            i = len(points)
            if back and points:
                points.pop(); i -= 1
            elif trigger:
                if in_range and len(samples) >= 3:
                    points.append((statistics.median(s[1] for s in samples), statistics.median(s[2] for s in samples)))
                    print("point", len(points), points[-1], flush=True)
                    message = ""
                    if len(points) == len(targets):
                        mapper = core.Mapper(build_cal(), cfg.get("edge"))
                        filt.reset(); hits.clear()
                else:
                    message = "Pistolet nie widzi ekranu - podejdz blizej / popraw celowanie"
            if len(points) < len(targets):
                for j, (tx, ty) in enumerate(targets):
                    pygame.draw.circle(screen, (70, 70, 90) if j != len(points) else (0, 0, 0), (int(tx * W), int(ty * H)), 6)
                tx, ty = targets[len(points)]
                crosshair(int(tx * W), int(ty * H), (255, 60, 60))
                text(font, f"Kalibracja G'AIM'E: punkt {len(points) + 1} z {len(targets)}", H // 2 - H // 10)
                text(small, "Wyceluj w czerwony krzyzyk i nacisnij spust", H // 2 - H // 20)
                text(small, "B (przod prawy) = cofnij,  Q (tyl prawy) = anuluj", H // 2)
                text(small, "w zasiegu" if in_range else "POZA EKRANEM", H // 2 + H // 20,
                     (80, 220, 80) if in_range else (230, 80, 80))
        else:
            if trigger and not in_range:  # shot off the screen = calibrate again
                points.clear(); mapper = None
                targets = default_targets
                new_calibration = True
                continue
            if save:
                result = build_cal() if new_calibration else None
                saved = True
                break
            if (more and level < core.SMOOTHING_MAX) or (back and level > 0):
                level += 1 if more else -1
                filt, use_filter = make_filter()
                print("smoothing level", level, core.smoothing_params(level), flush=True)
            for tx, ty in targets:
                crosshair(int(tx * W), int(ty * H), (90, 90, 120), max(10, H // 60))
            if in_range:
                nx, ny = mapper.map(raw[0], raw[1])
                sx, sy = nx * W, ny * H
                if use_filter:
                    sx, sy = filt.process(raw[0], raw[1], (sx, sy), now)
                if trigger and toggle_box.collidepoint(sx, sy):
                    borders = not borders
                    print("borders", borders, flush=True)
                elif trigger:
                    hits.append((int(sx), int(sy)))
            else:
                filt.reset()
            # white border toggle (shoot it)
            pygame.draw.rect(screen, (40, 90, 50) if borders else (60, 40, 40), toggle_box)
            pygame.draw.rect(screen, (230, 230, 230), toggle_box, 3)
            img = small.render(f"Biala ramka w grach: {'TAK' if borders else 'NIE'}  (strzel tutaj)", True,
                               (240, 240, 240))
            screen.blit(img, img.get_rect(center=toggle_box.center))
            if in_range:
                crosshair(int(sx), int(sy), (60, 220, 255))
            for hx, hy in hits[-30:]:
                pygame.draw.circle(screen, (255, 200, 0), (hx, hy), 7)
            # smoothing level bar
            bw, bh = W // 3, max(14, H // 60)
            bx, by = (W - bw) // 2, H // 2 + H // 7
            pygame.draw.rect(screen, (60, 60, 80), (bx, by, bw, bh), 2)
            if level:
                pygame.draw.rect(screen, (60, 220, 255), (bx + 3, by + 3, (bw - 6) * level // core.SMOOTHING_MAX, bh - 6))
            text(font, "Test: celownik powinien byc tam, gdzie celujesz", H // 2 - H // 12)
            text(small, "Spust = strzal probny,  Space (przod lewy) = ZAPISZ,  Q (tyl prawy) = anuluj",
                 H // 2 - H // 30)
            text(small, "Strzal poza ekran = kalibracja od nowa", H // 2 + H // 60)
            text(font, f"Wygladzanie: {level} / {core.SMOOTHING_MAX}" + ("  (wylaczone)" if not level else ""),
                 H // 2 + H // 9)
            text(small, "C (tyl lewy) = mocniej,  B (przod prawy) = slabiej", H // 2 + H // 5)
        if message:
            text(small, message, H - H // 10, (255, 180, 0))
        pygame.display.flip()
        clock.tick(120)

    pygame.quit()
    for d in devs:
        try:
            d.ungrab()
        except OSError:
            pass
    if not saved:
        print("cancelled, config unchanged")
        return 1
    cfg = core.load_config()
    if result is not None:
        cfg["calibration"] = result
    cfg["filter"].update(core.smoothing_params(level))
    cfg["borders"] = borders
    core.save_config(cfg)
    print("saved", core.CONFIG_PATH, "smoothing", cfg["filter"], "borders", borders,
          "calibration", result or "unchanged")
    return 0


if __name__ == "__main__":
    sys.exit(main())
