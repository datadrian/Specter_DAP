# UFO DAP

One program for optical sky tracking and multi-sensor data acquisition. It runs PTZ
cameras, detects and follows objects in the sky, rules out known objects, triangulates
between two sites, monitors RF and environmental sensors, and records everything an event
produces in one folder. It replaces the separate OTDAU and Mission Control tools.

## Run

Double-click **`UFO DAP.bat`**, or:

```powershell
python -m ufodap
```

It opens in its own app window. Closing that window stops the program. Requirements are
Python 3.11+ with `numpy` and `opencv-python`; recording uses ffmpeg, found on PATH or in the
OTDAU install. With no cameras attached it runs on the built-in sky simulator, and every
simulated frame and recording is labelled as simulated.

## Workspaces (keys 1–4)

| | |
|---|---|
| **OPS** | Live video from both DAUs with tracking overlay, camera controls (auto-detect, follow, auto-zoom, jog, home, cue the other camera), target analysis with rule-outs, triangulation, tactical map, event log. Click the video to designate a target. |
| **SENSORS** | RF spectrum with waterfall, sky dome (sun, moon, aircraft, camera pointing), ADS-B air-traffic table, environmental sensor package, weather. |
| **EVENTS** | Recorded events: playback of the annotated, path and raw videos, targets, triangulation, files. Data-submission packager. |
| **SETUP** | Cameras and sites, live tuning of detection, tracking, follow, recording and sensor triggers, and the simulation director. |

Shortcuts: `R` toggles manual recording, `M` adds a note to the log.

## How it works

* **Detection**: differences against a learned background while the head is still, with a
  local-contrast detector to hold a lock while it moves. Thresholds follow the measured
  noise, so the same settings work by day and by night.
* **Qualification**: a track must persist and actually travel before it can lock, which
  rejects stars, twinkle and flicker.
* **Follow**: tracking is done in az/el (world angles), not pixels. The PTZ is driven by
  angular error plus the target's own angular rate (feed-forward), so the camera's own motion
  doesn't confuse the tracker.
* **Rule-outs**: ADS-B aircraft (by angle, and in 3D once triangulated), moon/sun, slow
  sidereal-like drift (stars/planets), bird (close and slow), satellite (very high).
  Identified aircraft are followed for `release_identified_s`, then dropped and ignored.
* **Triangulation**: rays from two sites meet at their closest approach. The fix reports
  altitude, range from each site, speed, miss distance and quality. An unidentified target
  on one DAU automatically cues the other DAU.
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

## Connecting the Dahua PTZ

In SETUP, choose **IP camera** for the DAU, enter the IP, username and password, save, and
restart. Then calibrate. The raw ONVIF → degrees mapping in `config/system.json`
(`pan_offset`, `pan_scale`, `tilt_offset`, `tilt_scale`) was fitted from a single reading and
needs checking against the camera's on-screen P/T. `north_offset_deg` aligns pan 0 to true
north, and each site needs its real latitude, longitude and altitude for ADS-B and
triangulation to line up.

## Live sensors

* **ADS-B**: run readsb or dump1090 with an RTL-SDR and set `adsb.source` to `dump1090`.
* **RF**: install the rtl-sdr tools and set `rf.source` to `rtl_power`.
* **Sensor package**: set `sensors.source` to `serial`. The device sends one JSON object per line.
* **Weather**: set `weather.source` to `open-meteo`. This sends site A's coordinates to api.open-meteo.com.

## Tests

```powershell
python -m unittest discover -s tests -v
```
