#!/usr/bin/env python3
"""Fullscreen calibration for the G'AIM'E lightgun on Batocera (pygame on labwc Wayland, or Xorg on Batocera 38).

Aim at each target and pull the trigger. 3x3 targets by default (least-squares homography), --points 4 for
the 4 corners only, --grid 3|4 for the Windows-style inverse-distance grid.
Gun buttons: trigger = record a shot (3 per target), B = back one shot, Q = cancel. A shot on the gun's clamp
limits (too close to the screen edge) is refused, and a shot far from the other two at the same target is
dropped and taken again. Each target uses the per-axis median of its shots. After the last target a
least-squares fit through all targets sends one target that does not fit the others back to be shot again.
Test screen: trigger = test shot, C = more smoothing, B = less smoothing (level 0..10, live), Space = save,
shot at the "shot lookback" box = 0/30/60/100 ms (test shots use it, like the daemon),
shot at the "white border" box = border on/off (shown here, drawn by Batocera in games), shot off the
screen = calibrate again, Q = cancel. --smoothing opens the test screen with the saved calibration
(then only smoothing and border are saved).
Two guns: --port/--player pick one (the daemon passes them); without them, with two guns connected, the
first gun that pulls the trigger is calibrated. Calibration and smoothing are saved per player.
The daemon must be stopped while this runs (it grabs the gun); the ports launcher handles that.
"""
from __future__ import annotations

import argparse
import math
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
    # Xorg + openbox (Batocera 38, and 44 on x86); 44 locks the display with an auth cookie
    os.environ.setdefault("DISPLAY", ":0")
    os.environ.setdefault("SDL_VIDEODRIVER", "x11")
    if "XAUTHORITY" not in os.environ:
        import glob
        for _auth in ["/var/lib/.Xauthority"] + sorted(glob.glob("/userdata/system/.serverauth.*"), key=os.path.getmtime,
                                                         reverse=True):
            if os.path.exists(_auth):
                os.environ["XAUTHORITY"] = _auth
                break

import pygame  # noqa: E402
from evdev import ecodes  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gaime_core as core  # noqa: E402

MARGIN = 0.10
GRID_MARGIN = 0.08  # the gun clamps up to ~6% from the bottom edge; targets must stay clear of it
SAMPLE_MS = 200
SHOTS = 3  # shots per target
SHOT_SPREAD = 350  # raw units: a shot further than this from the other shots' median is taken again
SHOT_GAP_MS = 200  # ignore trigger re-edges (switch flutter) closer than this
LOOKBACK_STEPS = (0, 30, 60, 100)  # ms, shot at the lookback box cycles through these
FIT_FAIL_PX = 0.08  # still off by more than this * screen width after the retry = calibration failed, start over
FIT_OUTLIER_PX = 0.03  # a target whose fit residual exceeds max(this * screen width, 3 x median) is shot again


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--points", type=int, choices=(4, 9), default=9)
    ap.add_argument("--grid", type=int, choices=(3, 4), default=0)
    ap.add_argument("--timeout", type=float, default=300, help="give up after this many seconds")
    ap.add_argument("--smoothing", action="store_true", help="skip calibration, only adjust smoothing")
    ap.add_argument("--port", help="USB port of the gun to calibrate (e.g. 1-2)")
    ap.add_argument("--player", type=int, help="player number of that gun")
    args = ap.parse_args()

    guns = core.find_guns()
    if args.port:
        for g in [g for g in guns if g[0] != args.port]:
            for d in g[1:]:
                d and d.close()
        guns = [g for g in guns if g[0] == args.port]
    if not guns:
        print("G'AIM'E not found", file=sys.stderr)
        return 2
    for g in guns:
        for d in g[1:]:
            d and d.grab()

    if args.grid:
        targets = core.grid_targets(args.grid, GRID_MARGIN)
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

    cfg_all = core.load_config()
    if len(guns) > 1:
        guns = choose_gun(guns, screen, font, small, clock, W, H, args.timeout)
        if not guns:
            pygame.quit()
            print("cancelled, no gun chosen")
            return 1
    port, touch, keys = guns[0]
    devs = [d for d in (touch, keys) if d is not None]
    players, players_changed = core.assign_players(cfg_all, [port])
    player = args.player or players[port]
    print(f"calibrating player {player} (USB port {port})", flush=True)
    cfg = core.player_config(cfg_all, player)
    raw = [5000, 5000]
    # BTN_TOOL_PEN (in range) is a held state: read it now, an event only comes when it changes
    in_range = ecodes.BTN_TOOL_PEN in touch.active_keys()
    samples: list[tuple[float, int, int]] = []
    points: list[tuple[float, float]] = []
    shots: list[tuple[float, float]] = []  # shots at the current target
    redone: set[int] = set()  # targets already shot again after the fit check
    last_shot = 0.0

    def current():
        """Index of the target to shoot next (a target sent back by the fit check comes first)."""
        return points.index(None) if None in points else len(points)

    def complete():
        return len(points) == len(targets) and None not in points

    def fit_outlier():
        """Least-squares homography through all targets: (worst target if it does not fit the others and was not
        shot again yet, largest residual in px)."""
        if args.grid or len(points) < 6:
            return None, 0.0
        h = core.homography([list(p) for p in points], [list(t) for t in targets])
        if h is None:
            return None, float("inf")
        res = []
        for (rx, ry), (tx, ty) in zip(points, targets):
            nx, ny = core.apply_homography(h, rx, ry)
            res.append(math.hypot((nx - tx) * W, (ny - ty) * H))
        print("fit residuals px", [round(r) for r in res], flush=True)
        worst = max(range(len(res)), key=res.__getitem__)
        if res[worst] > max(FIT_OUTLIER_PX * W, 3 * statistics.median(res)) and worst not in redone:
            return worst, res[worst]
        return None, res[worst]

    mapper = None
    level = core.smoothing_level(cfg["filter"])
    prediction_ms = cfg["filter"].get("prediction_ms", 0.0)
    jump = cfg["filter"].get("jump_limit", 0.2) * W
    borders = bool(cfg.get("borders"))
    border_white, border_black = core.border_width(W)
    gap = W // 80
    toggle_box = pygame.Rect(W // 2 - 2 * (W // 7) - gap, int(H * 0.76), 2 * (W // 7), H // 11)
    lookback_box = pygame.Rect(W // 2 + gap, int(H * 0.76), 2 * (W // 7), H // 11)
    lookback = int(cfg.get("trigger_lookback_ms", 0) or 0)
    aim_history: list[tuple[float, float, float]] = []  # (ms, x, y) of the test crosshair

    def make_filter():
        p = core.smoothing_params(level)
        return core.CameraFrameFilter(p["min_cutoff"], p["beta"], prediction_ms, jump), p["mode"] == "frames"

    def draw_border(force=False):
        if borders or force:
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
        # the gun finds the screen by its edge: always show the white border while shooting the targets (the
        # screen is dark), on the test screen show it as it will be in games
        draw_border(force=not complete())
        if not complete():
            i = current()
            if back and shots:
                shots.pop(); message = ""
            elif back and points and None not in points:
                points.pop(); i -= 1; message = ""
            elif trigger and now - last_shot < SHOT_GAP_MS:
                print("shot ignored: too fast", flush=True)
                message = "Za szybko - odczekaj chwile miedzy strzalami"
            elif trigger:
                last_shot = now
                clamp = cfg.get("raw_clamp")
                if not in_range or len(samples) < 3:
                    message = "Pistolet nie widzi ekranu - podejdz blizej / popraw celowanie"
                elif any(core.raw_clamped(s[1:], clamp) for s in samples):
                    print("shot refused: clamped", raw, flush=True)
                    message = "Pistolet nie siega tego miejsca (za blisko krawedzi) - odsun sie / strzel jeszcze raz"
                else:
                    shot = (statistics.median(s[1] for s in samples), statistics.median(s[2] for s in samples))
                    shots.append(shot)
                    message = ""
                    print("shot", i + 1, len(shots), shot, flush=True)
                    if len(shots) == SHOTS:
                        # drop the shot furthest from the others if it is off by more than SHOT_SPREAD
                        mx = statistics.median(s[0] for s in shots); my = statistics.median(s[1] for s in shots)
                        far = max(shots, key=lambda s: math.hypot(s[0] - mx, s[1] - my))
                        if math.hypot(far[0] - mx, far[1] - my) > SHOT_SPREAD:
                            shots.remove(far)
                            print("shot dropped (outlier)", far, flush=True)
                            message = "Jeden strzal odstawal od pozostalych - strzel jeszcze raz w ten sam punkt"
                        else:
                            if i < len(points):
                                points[i] = (mx, my)
                            else:
                                points.append((mx, my))
                            print("point", i + 1, points[i], "from", shots, flush=True)
                            shots.clear()
                            if complete():
                                bad, worst_px = fit_outlier()
                                if bad is not None:
                                    print("point", bad + 1, "does not fit the others, shoot it again", flush=True)
                                    points[bad] = None; redone.add(bad)
                                    message = f"Punkt {bad + 1} nie pasuje do pozostalych - strzel w niego jeszcze raz"
                                elif worst_px > FIT_FAIL_PX * W:
                                    print(f"calibration failed (worst residual {worst_px:.0f} px), start over", flush=True)
                                    points.clear(); redone.clear()
                                    message = ("Kalibracja nieudana - pistolet gubil ekran. Stan na wprost ekranu, "
                                               "2-3 m od niego, i sprobuj jeszcze raz")
                                else:
                                    mapper = core.Mapper(build_cal(), cfg.get("edge"))
                                    filt.reset(); hits.clear()
            if not complete():
                i = current()
                for j, (tx, ty) in enumerate(targets):
                    pygame.draw.circle(screen, (70, 70, 90) if j != i else (0, 0, 0), (int(tx * W), int(ty * H)), 6)
                tx, ty = targets[i]
                crosshair(int(tx * W), int(ty * H), (255, 60, 60))
                text(font, f"Kalibracja G'AIM'E, gracz {player}: punkt {i + 1} z {len(targets)}",
                     H // 2 - H // 10)
                text(small, f"Wyceluj w czerwony krzyzyk i strzel {SHOTS} razy  (strzal {len(shots) + 1} z {SHOTS})",
                     H // 2 - H // 20)
                text(small, "B (przod prawy) = cofnij strzal,  Q (tyl prawy) = anuluj", H // 2)
                text(small, f"wersja {core.VERSION}", H - H // 30, (110, 110, 130))
                text(small, "w zasiegu" if in_range else "POZA EKRANEM", H // 2 + H // 20,
                     (80, 220, 80) if in_range else (230, 80, 80))
        else:
            if trigger and (not in_range or core.raw_clamped(raw, cfg.get("raw_clamp"))):  # shot off the screen = calibrate again
                points.clear(); shots.clear(); redone.clear(); mapper = None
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
                aim_history.append((now, sx, sy))
                while aim_history and now - aim_history[0][0] > max(LOOKBACK_STEPS) + 200:
                    aim_history.pop(0)
                if trigger:
                    # the shot uses the aim from `lookback` ms before the pull, as the daemon does in games
                    old = [(x, y) for t, x, y in aim_history if now - t >= lookback]
                    px, py = old[-1] if old else (sx, sy)
                    if toggle_box.collidepoint(px, py):
                        borders = not borders
                        print("borders", borders, flush=True)
                    elif lookback_box.collidepoint(px, py):
                        later = [v for v in LOOKBACK_STEPS if v > lookback]
                        lookback = later[0] if later else LOOKBACK_STEPS[0]
                        hits.clear()
                        print("trigger lookback ms", lookback, flush=True)
                    else:
                        hits.append((int(px), int(py)))
            else:
                filt.reset(); aim_history.clear()
            # white border toggle (shoot it)
            pygame.draw.rect(screen, (40, 90, 50) if borders else (60, 40, 40), toggle_box)
            pygame.draw.rect(screen, (230, 230, 230), toggle_box, 3)
            img = small.render(f"Biala ramka w grach: {'TAK' if borders else 'NIE'}  (strzel tutaj)", True,
                               (240, 240, 240))
            screen.blit(img, img.get_rect(center=toggle_box.center))
            pygame.draw.rect(screen, (40, 60, 90), lookback_box)
            pygame.draw.rect(screen, (230, 230, 230), lookback_box, 3)
            img = small.render(f"Cofniecie strzalu: {lookback} ms  (strzel tutaj)", True, (240, 240, 240))
            screen.blit(img, img.get_rect(center=lookback_box.center))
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
            text(font, f"Test (gracz {player}): celownik powinien byc tam, gdzie celujesz", H // 2 - H // 12)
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
        core.store_player(cfg, player, "calibration", result)
    f = dict(core.player_config(cfg, player)["filter"])
    f.update(core.smoothing_params(level))
    core.store_player(cfg, player, "filter", f)
    core.store_player(cfg, player, "trigger_lookback_ms", lookback)
    cfg["borders"] = borders
    if players_changed:
        cfg["players"] = {**(cfg.get("players") or {}), port: player}
    core.save_config(cfg)
    print("saved", core.CONFIG_PATH, "player", player, "smoothing", f, "borders", borders, "lookback", lookback,
          "calibration", result or "unchanged")
    return 0


def choose_gun(guns, screen, font, small, clock, W, H, timeout):
    """Two guns connected: the first one that pulls the trigger is calibrated, the others are released."""
    start = time.monotonic()
    chosen = None
    while chosen is None and time.monotonic() - start < timeout:
        for ev in pygame.event.get():
            if ev.type == pygame.QUIT or (ev.type == pygame.KEYDOWN and ev.key == pygame.K_ESCAPE):
                return []
        for g in guns:
            for d in g[1:]:
                if d is None:
                    continue
                try:
                    for e in d.read():
                        if e.type == ecodes.EV_KEY and e.value == 1 and e.code in (ecodes.BTN_TOUCH, ecodes.KEY_Q):
                            if e.code == ecodes.KEY_Q:
                                return []
                            chosen = chosen or g
                except BlockingIOError:
                    pass
        screen.fill((12, 12, 18))
        for f, s, y in ((font, "Podlaczone sa dwa pistolety", H // 2 - H // 12),
                        (small, "Pociagnij spust pistoletu, ktory chcesz skalibrowac", H // 2),
                        (small, "Q (tyl prawy) = anuluj", H // 2 + H // 20)):
            img = f.render(s, True, (230, 230, 230))
            screen.blit(img, img.get_rect(center=(W // 2, y)))
        pygame.display.flip()
        clock.tick(60)
    for g in guns:
        if g is not chosen:
            for d in g[1:]:
                if d is not None:
                    try:
                        d.ungrab()
                    except OSError:
                        pass
                    d.close()
    if chosen:
        time.sleep(0.3)  # let go of the trigger: drop that press so it is not taken as the first point
        for d in chosen[1:]:
            if d is not None:
                try:
                    list(d.read())
                except BlockingIOError:
                    pass
    return [chosen] if chosen else []


if __name__ == "__main__":
    sys.exit(main())
