# UFO DAP

One program for optical sky tracking and multi-sensor data acquisition. It runs PTZ
cameras, detects and follows objects in the sky, rules out known objects, triangulates
between two sites, monitors RF and environmental sensors, and records everything an event
produces in one folder. It replaces the separate OTDAU and Mission Control tools.

## Install (Windows, about 5 minutes)

**1. Install Python** (skip this step if you already have Python 3.11 or newer)
Download it from [python.org/downloads](https://www.python.org/downloads/). On the installer's first
page, tick **"Add python.exe to PATH"**, then click *Install Now*.

**2. Get UFO DAP**
On this GitHub page, click the green **Code** button, then **Download ZIP**. Unzip it to `C:\ufodap`.
The repository is private, so sign in to GitHub with an account that has access first.
With git installed, you can clone it instead:

```powershell
git clone https://github.com/datadrian/Specter_DAP.git C:\ufodap
```

**3. Run the installer**
Double-click **`Install UFO DAP.bat`** in the folder. It:
- checks Python;
- installs the Python packages;
- offers to install ffmpeg, which records event videos;
- offers to put a **UFO DAP** shortcut on the desktop.

You can run it again at any time, for example after an update.

**4. Start it**
Double-click the desktop shortcut or **`UFO DAP.bat`**. It opens in its own window. To stop it, close
that window.

On the first start there is no camera yet, so it runs on the built-in **simulated sky**. Every simulated
frame and recording is labelled SIM. To connect real cameras, open **SETUP → RUN SETUP WIZARD**. The full
hardware guide is [`docs/FIELD_SETUP.md`](docs/FIELD_SETUP.md).

| Problem | Fix |
|---|---|
| The installer says Python was not found | Reinstall Python with *Add python.exe to PATH* ticked, then run the installer again |
| Nothing happens when you start UFO DAP | Run `python -m ufodap` in a PowerShell window in the folder to see the error |
| It is still running after you closed the window | `Get-Process pythonw*, ffmpeg -ErrorAction SilentlyContinue \| Stop-Process -Force` |
| Events have no video | ffmpeg is missing: `winget install Gyan.FFmpeg`, then restart UFO DAP |

**Updating:** download the ZIP again and unzip it over the old folder. If you cloned it, run `git pull`.
Your settings in `config\system.json` and your recordings in `data\` are not part of the download, so
an update never overwrites them.

## Workspaces (keys 1–4)

| | |
|---|---|
| **OPS** | Live video from both DAUs with tracking overlay, camera controls (auto-detect, follow, auto-zoom, jog, home, cue the other camera, autofocus and manual focus), target analysis with rule-outs, triangulation, tactical map, event log. Click the video to designate a target. Per camera: **NIGHT** (black sky, distinct stars; display only), **FULL RES** (the camera's own resolution, up to 4K), **SKY** (labels stars from the 9,096-star Yale Bright Star Catalogue, planets, the Moon and satellites on the video; the labels are matched to the dots really in the picture, which corrects the head's pointing error; with SKY on, click a dot to identify it, Shift+click to designate a target), **CONST** (constellation lines and names), **ALL STARS** (names every catalogued star in view, not just the named and brightest), **STAR ALIGN** (calibrates north, level and the true field of view from 10 or more matched stars), **SKY VIEW** (the whole picture full screen with nothing drawn on it; move the mouse for a bar with the overlays, labels, night view, the photo controls, and the long exposure or all-sky picture, which update as they are made), **EXPOSE / SURVEY / ALL NIGHT** (star photography, below), **STAR CHECK** (nudges the camera to tell stars from hot pixels and grain, then sets the night view's black point so at least 4 in 5 dots shown are stars, and masks the hot pixels) and fullscreen. |
| **SENSORS** | RF spectrum with a waterfall kept by the engine (it fills in even with no page open, and survives restarts), sky dome (sun, moon, named stars and planets, satellites, aircraft, camera pointing), ADS-B air-traffic table, environmental sensor package, weather. |
| **EVENTS** | Recorded events: playback of the annotated, path and raw videos, targets, triangulation, files. Data-submission packager. |
| **SETUP** | Cameras and sites, live tuning of detection, tracking, follow, recording and sensor triggers, and the simulation director. |

Shortcuts: `R` toggles manual recording, `M` adds a note to the log.

## Star photography

The camera's shutter stops at a fraction of a second, so a long exposure is made by stacking: frames are
summed into short subs (as long as the sky takes to drift half a pixel), each sub is matched to the stars and
warped onto the first as the sky turns, and the subs are averaged. A session starts with seven small nudges
(dithering) to measure the sensor's own pattern of hot pixels, bands and marks, which is taken out of every sub,
and the pattern keeps being refined from the subs as the sky drifts.

| | |
|---|---|
| **EXPOSE** | the section in view for 1-60 minutes |
| **SURVEY** | the whole sky above 15° in ~21 overlapping tiles (2-3 minutes), joined into one all-sky picture |
| **ALL NIGHT** | stays on the section (re-aiming as it moves west), a survey every 15 minutes, until dawn; then compiles the deep stack, a star-trail picture and timelapses of the section and the surveys |

A target the detector locks onto takes priority: the photos pause and resume once the event is over.
Results go to `data/photos/<date>/<time>_<mode>/`: `deep.png` (16-bit), `deep.jpg`, `trails.jpg`,
`section/` (one picture a minute), `survey/<time>/allsky.jpg` and its tiles, the timelapses, and `photo.json`.

## How it works

* **Detection**: differences against a learned background while the head is still, with a
  local-contrast detector to hold a lock while it moves. Thresholds follow the measured
  noise, so the same settings work by day and by night.
* **Qualification**: a track must persist and travel along a steady path before it can lock.
  This rejects stars, twinkle, flicker and grain.
* **Holding the lock**: while following, the lock only accepts detections about as strong as the
  target has been, and ignores anything that stays fixed on the sky (stars sweeping past). When the
  target fades, the lock coasts briefly and is then lost, so it doesn't wander off on noise.
* **Follow**: tracking is done in az/el (world angles), not pixels. The PTZ is driven by
  angular error plus the target's own angular rate (feed-forward), so the camera's own motion
  doesn't confuse the tracker. A new lock starts in **ACQUIRE**: the head comes round gently (at most a
  tenth of the view per second, at low gain) so it doesn't swing past the target or lose it on the way,
  and stops if the target goes missing. Once the target has sat near the centre, **FOLLOW** holds it there
  and **auto zoom** closes in one short step at a time, pausing after each to check the lock held. How far
  it zooms depends on the target: the view stays wide enough that the target needs ~4 s to cross half of
  it, and the tracking wobble stays small within it. It backs out as soon as the target slips, and goes
  back to the wide view when the lock ends. All of this depends on the camera's **video delay** being
  right (calibration measures it from the picture's own motion; the 5A825 shows ~0.55 s).
* **Rule-outs**: ADS-B aircraft (by angle, by motion, and in 3D once triangulated), moon/sun, slow
  sidereal-like drift (stars/planets), bird (close and slow), satellite (very high).
  Identified aircraft are followed for `release_identified_s`, then dropped and ignored.
  *By motion*: a target up to `adsb.motion_gate_deg` (6°) from an aircraft is that aircraft when,
  over at least `motion_min_s` of track, it crosses the sky in the same direction at the same speed
  and follows the same path once the steady offset is taken out. The UNIDENTIFIED alert waits 8 s
  so that this can happen first.
* **ALIGN TO AIRCRAFT**: an aircraft ADS-B reports is a light at a known place in the sky, so the
  steady offset from every clean pass of 8 s or more measures the camera's alignment. The button
  shows how many planes have been measured, lights up when they say the camera is 0.3° or more off,
  and corrects north and level. North and level are kept in `north_offset_deg` and
  `level_offset_deg`, apart from the raw angle mapping, so calibration's angle step cannot undo
  a star, sun or aircraft alignment.
* **Triangulation**: rays from two sites meet at their closest approach. The fix reports
  altitude, range from each site, speed, miss distance and quality. An unidentified target
  on one DAU automatically cues the other DAU.
* **Two cameras together** (the selector in each camera's controls):
  * **INDEPENDENT**: each camera on its own (cameras at different sites still hand unidentified targets over
    for triangulation).
  * **LINKED**: both point the same way; jog, aim, zoom and home on either camera move both.
  * **SPLIT SKY**: each camera watches its own part of the sky (side by side by default; SET HOME on the
    second camera picks its own), twice the coverage.
  * In LINKED and SPLIT SKY, whatever either camera locks onto, the other turns to: it is steered onto the
    target from the first camera's track, then takes its own lock and follows (and zooms) by itself. When
    the target is gone each goes back to its own part of the sky.
  * **MATCH CAMERAS** makes cameras at the same site point exactly the same way. Both go to the same
    spot, the pictures are compared (scenery by day, star patterns at night), and the second camera's
    north, level and field of view are corrected, in up to three passes. Cameras at different sites use
    STAR ALIGN on each instead: the stars are far enough away that both then agree.
* **Triggers**: a qualified track starts an event. RF and sensor anomalies are logged, and
  can optionally start one too.

## Event folder (`data/events/<date>/EVT-…_<TAGS>/`)

| File | Contents |
|---|---|
| `camN_annotated.mp4` | video with text overlay (PTZ, FOV, frame no., UTC, target), including pre-trigger time |
| `camN_raw.mp4` | untouched camera stream at native resolution (real cameras) |
| `camN_path.mp4` | path of target detections; sharp turns circled |
| `camN_track.csv` | per-frame PTZ and target values |
| `frames/` | full-resolution JPEG every N frames |
| `triangulation.csv`, `air_traffic.csv`, `rf_spectrum.csv`, `sensors.csv`, `weather.csv` | fused sensor data |
| `system_config.json`, `event.json` | configuration in force (password redacted), summary |

Folder tags: `SHARPTURN`, `TRI`, `ADSB`, `UNID`, `SIM`.
A sharp turn is a change of heading of 50 degrees or more between 0.6 s windows of the track. Each window is
averaged, a leg only counts when it moved clearly more than the fixes scatter, and nothing is compared across
a gap where the tracker lost the target, so a faint plane's jitter is not reported as turns.

## Going to real hardware

**`docs/FIELD_SETUP.md`** is the step-by-step guide: installs, the two SDR dongles, first-camera
bring-up, two-site networking, phone view and push alerts, and what has only been proven in the simulator.

The setup wizard (SETUP → RUN SETUP WIZARD) covers all of it:

* **Cameras**: scan the network or enter IP / user / password; the password stays in the local,
  git-ignored `config/system.json` and is masked in everything that is recorded.
* **Aim & Align**: SKY MODE (removes on-screen text, turns off the camera's own tracking and tours),
  focus lock, alignment to the Moon or a named star/planet, and **calibration**, which measures the real
  field of view, zoom table, pan/tilt direction, head speed, head lag and video delay.
* **Aircraft (ADS-B)**: `receiver` (a second RTL-SDR dongle, decoded by the built-in Mode S decoder in `modes.py`), `online`
  (adsb.lol with airplanes.live as backup — free, no API key, position rounded to ~1 km), `hybrid`, `sim` or `off`.
* **RF**: a wideband sweep on its own dongle (`rf.device_index`), straight through `rtlsdr.dll` in `tools/` — no rtl_power needed.
* **Sky catalogue**: stars (Yale BSC5, to magnitude 6.5), constellations, planets and the Moon are named offline (sources in `ufodap/catalog/CREDITS.md`); satellites need
  `pip install sgp4` and download public orbital elements from CelesTrak once a day.
* **Sensor package**: `serial` — the device sends one JSON object per line.
* **Weather**: `open-meteo` sends site A's coordinates to api.open-meteo.com.
* **Alerts & remote**: push alerts through ntfy; PIN-protected remote access from other devices on the
  network or over a VPN such as Tailscale (`http://<this computer>:8040/`). By default a remote device only
  watches and adds log notes. With **full control** on (needs a PIN of 6-8 digits), a signed-in device can do
  everything the main screen can: computers get the dashboard, phones get a phone page (`/m`) with go live,
  detect / follow / zoom / manual, sky labels, pair mode, photography, a hold-to-move pad, tap to designate
  or centre, and the recorded events. 15 wrong PINs from any devices in 15 minutes pause remote sign-in.

A real source that is missing shows as a red chip and a failed pre-flight line; it is never replaced
by simulated data. **START REHEARSAL** swaps in the simulator without touching the saved settings.

Other tools: alert tones and spoken callouts, night (red) mode, a wall display for a second screen
(`/?wall=1`), event thumbnails, a session report written at END SESSION, and DOWNLOAD DIAGNOSTICS.
A live session survives a restart of the program (an update, a crash, a settings change): started again
within 30 minutes, it goes live again with the same session and its events.
Live video is served on the main port + 1 (8041) so it never starves commands.

## Tests

```powershell
python -m unittest discover -s tests -v
```
