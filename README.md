# G'AIM'E lightgun for Batocera

Makes the **G'AIM'E** lightgun (Tassei Denki, USB `2E2C:0631`) work as a real lightgun in
[Batocera](https://batocera.org) (tested on Batocera 43, Raspberry Pi 5, 4K TV, Batocera 38, x86_64 PC, 1080p, and Batocera 44,
x86_64 PC, 4K). The calibration screen uses Wayland when it is running (Batocera 41+) and falls back to Xorg (`DISPLAY=:0`)
on older versions.

## How it works

On Linux the gun shows up as two input devices:

| Interface | Device | What it sends |
|---|---|---|
| MI_00 | keyboard | `KEY_SPACE`, `KEY_B`, `KEY_C`, `KEY_Q` (the four side buttons) |
| MI_01 | single-touch digitizer | `ABS_X`/`ABS_Y` 0..10000, `BTN_TOUCH` = trigger, `BTN_TOOL_PEN` = aiming at the screen |

`gaime_gun.py` grabs both and creates one virtual absolute mouse called **`GAIME Lightgun calibrated`**.
Batocera's own `/etc/udev/rules.d/99-gun-calibrator.rules` tags every device whose name ends with
` calibrated` as `ID_INPUT_GUN=1` + `ID_INPUT_MOUSE=1`, so configgen sets the gun up in RetroArch, MAME,
Flycast, etc. without any extra udev rule.

Pipeline per report: calibration (least-squares homography from 9 points, or 4 points, or a 3x3/4x4
inverse-distance grid) → camera-frame filter → jump guard → One Euro smoothing (level 0..10, default 5 =
MinCutoff 1.0, Beta 0.003; every 2 levels halve both; 0 = no filter).
The gun's camera sees the screen ~30x/s but reports at 250 Hz by extrapolating; the filter keeps only the
real camera frames, which removes most of the jitter. Ported from the Windows apps GaimePcBridge / GaimeRetroBat.

The camera finds the screen by its edge, so on black or very bright pictures (e.g. the game list) it loses
the edge and reports positions far away in random directions. The jump guard holds a frame that lands
more than `"jump_limit"` (fraction of the screen width, default 0.2, 0 = off) from the last good one until
the next frame confirms it.

The gun clamps its output to 99..9900, so a report on those limits means it lost the screen: it is treated as
off-screen (`"raw_clamp"`, `[]` = off). Pulling the trigger shakes the gun, so a shot uses the aim from
`"trigger_lookback_ms"` (default 60) before the pull and holds the crosshair there for `"trigger_hold_ms"`
(default 80).

`"gun_mode": "single"` or `"auto"` sets the gun's own trigger mode (autofire) through its HID config
interface (USB interface 2, protocol from [gaime_mods](https://github.com/mattkanwisher/gaime_mods));
`null` (default) leaves the gun alone.

## Default buttons

| Gun | Batocera gun button | RetroArch default |
|---|---|---|
| trigger | `left` | trigger |
| trigger while aiming off-screen | `right` | offscreen shot / reload |
| `KEY_SPACE` (front-left) | `right` | reload |
| `KEY_B` (front-right) | `2` | aux A / pedal / cover |
| `KEY_C` (rear-left) | `1` | select / coin (hold 3 s = calibration) |
| `KEY_Q` (rear-right) | `middle` | start |

Change them in `/userdata/system/configs/gaime/config.json` (`"buttons"`), then
`/userdata/system/services/gaime reload`.

## Install

Copy this repository to Batocera (e.g. via the `share` network folder) and run over SSH:

```sh
sh install.sh
```

It installs into `/userdata` only (no overlay changes, survives updates):

- `/userdata/system/gaime/` – the daemon and the calibration tool
- `/userdata/system/services/gaime` – service, enabled with `batocera-services enable gaime`
- `/userdata/roms/ports/GAIME Kalibracja.sh` – calibration entry in **Ports**
- `/userdata/roms/ports/GAIME Wygladzanie.sh` – smoothing entry in **Ports** (test screen without calibrating)
- config: `/userdata/system/configs/gaime/config.json`, log: `/userdata/system/logs/gaime-gun.log`

Uninstall: `batocera-services disable gaime`, `/userdata/system/services/gaime stop`, then delete the files above.

## Calibrate

Hold **`KEY_C`** on the gun for 3 seconds (works anywhere, the daemon hands the gun over to the
calibration and reloads it afterwards; change with `"calibration_combo"` / `"calibration_hold_s"` in the
config, `[]` turns it off), or start Ports → **GAIME Kalibracja** (update the game list first if it is not
there). Aim at each red cross and
pull the trigger 3 times. A shot the gun reports on its 99/9900 clamp (too close to the edge) is refused, and a
shot far from the other two is dropped and taken again; each target uses the median of its 3 shots, so one shaky
pull does not spoil the fit. After the last target, a target that does not fit the others is shot again (once).
`KEY_B` undoes the last shot. On the test screen the blue crosshair follows the gun; `KEY_SPACE` saves,
a shot off the screen starts over, `KEY_Q` cancels.

## Smoothing

On the test screen `KEY_C` = more smoothing, `KEY_B` = less (level 0..10, the crosshair changes live),
`KEY_SPACE` saves it with the calibration. Shoot the **"Cofniecie strzalu"** box to switch the shot lookback
between 0, 30, 60 and 100 ms (`"trigger_lookback_ms"`, per player): the yellow test shots use it the way the
daemon does in games, so shoot a few targets with each value and keep the one that lands closest. Ports → **GAIME Wygladzanie** opens the same test screen with the
saved calibration, so only the smoothing changes. More smoothing = steadier aim, but the crosshair lags
behind fast moves.

## Two guns

Every connected gun gets its own virtual lightgun: `GAIME Lightgun calibrated` (player 1) and
`GAIME Lightgun P2 calibrated` (player 2). Players are fixed per USB port (`"players"` in the config, e.g.
`{"1-2": 1, "3-2": 2}`; swap the numbers to swap the guns). Player 2 keeps its own calibration and smoothing in
`"player2"` (it uses player 1's until it is calibrated). Hold `KEY_C` on the gun you want to calibrate; Ports →
GAIME Kalibracja asks you to pull the trigger of the gun to calibrate when two are connected. The white
border setting is shared.

## White border in games

Shoot the **"Biala ramka w grach"** box on the test screen to turn the white lightgun border on/off (it is
shown on the calibration screens too), `KEY_SPACE` saves it (`"borders"` in the config). The daemon then
writes `/run/udev/rules.d/99-gaime-borders.rules` (tmpfs, rewritten on every start), which tags the virtual
gun with `ID_INPUT_GUN_NEED_BORDERS=1` like Batocera's Sinden rule, and configgen draws its border in games
(size: Batocera's gun border size setting). Not in the Batocera menu.

## Versions

The version is in `gaime/gaime_core.py` (`VERSION`), in the log on every daemon start
(`G'AIM'E lightgun daemon vX.Y`) and on the calibration screen. Each version has a git tag `vX.Y`.

| Version | Date | What changed |
|---|---|---|
| 2.5 | 2026-12-02 | Calibration: white border always shown while shooting the targets; a fit that is still far off after the retry is refused and the calibration starts over |
| 2.4 | 2026-12-02 | Calibration screen on Batocera 44 x86 (Xorg with an auth cookie) |
| 2.3 | 2026-12-01 | Calibration: 200 ms between shots (was 400), a shot that comes too fast says so on screen |
| 2.2 | 2026-12-01 | Shot lookback (0/30/60/100 ms) set per player on the test screen; test shots use it |
| 2.1 | 2026-12-01 | Calibration: 3 shots per target, shots on the 99/9900 clamp refused, outlier shots and targets taken again, 400 ms between shots, `--grid` margin 8% |
| 2.0 | 2026-12-01 | Two guns (player per USB port, own calibration), shot uses the aim from before the trigger pull, 99/9900 clamp = off-screen, optional gun trigger mode |
| 1.4 | 2026-11-30 | Calibration screen on Batocera 38 (Xorg) |
| 1.3 | 2026-11-30 | White lightgun border in games, jump guard |
| 1.2 | 2026-11-30 | Smoothing level 0–10 on the test screen |
| 1.1 | 2026-11-30 | Hold C for 3 s to calibrate, new button layout, license |
| 1.0 | 2026-11-30 | First version: daemon and calibration |

---

## Po polsku (skrót)

Demon `gaime_gun.py` przejmuje pistolet G'AIM'E i tworzy wirtualny pistolet „GAIME Lightgun calibrated”,
który Batocera sama rozpoznaje jako lightgun. Instalacja: `sh install.sh` na Batocerze. Kalibracja:
przytrzymaj C przez 3 s albo Porty → „GAIME Kalibracja”: celuj w czerwone krzyżyki i strzel 3 razy w każdy, na ekranie testowym `Space` zapisuje. Wygładzanie (0–10): na ekranie testowym `C` mocniej,
`B` słabiej; bez kalibracji: Porty → „GAIME Wygladzanie”. Biała ramka w grach: strzel w pole „Biala ramka
w grach” na ekranie testowym. Filtr skoków odrzuca nagłe przeskoki celownika na czarnym lub białym obrazie.
Strzał trafia tam, gdzie celowałeś tuż przed pociągnięciem spustu. Dwa pistolety: gracz 1 i 2 są przypisani do
portów USB, każdy ma własną kalibrację (przytrzymaj C na pistolecie, który chcesz skalibrować).

## License

[PolyForm Noncommercial License 1.0.0](LICENSE): free to use, modify and share for any noncommercial purpose; commercial use is not permitted. Keep the `Required Notice` line when you share the software.
