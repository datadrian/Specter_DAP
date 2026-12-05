# UFO DAP — field setup

Everything needed to go from the simulator to real hardware, starting with **one camera**.
Work through it top to bottom the first time.

---

## 1. One-time installs on the control PC

| What | Why | How |
|---|---|---|
| **Python packages** | numpy, OpenCV, sgp4 (satellite names), the sensor unit's libraries | `Install UFO DAP.bat` does all of them (see the README) |
| **Zadig** | Gives Windows the driver RTL-SDR dongles need | zadig.akeo.ie — see step 2. Skip it if the dongles already work in another SDR program on this PC |
| **RTL-SDR driver library** | `rtlsdr.dll` and `libusb-1.0.dll`: dongle detection and the RF sweep use them directly | From any rtl-sdr Windows release, or copy them from another SDR program. Put both in `C:\ufodap\tools\` (a sub-folder is fine). `rtl_test.exe` / `rtl_power.exe` are not needed |
| **dump1090** (optional) | Not needed: UFO DAP decodes aircraft from the dongle itself. Only if you prefer it | Put `dump1090.exe` in `C:\ufodap\tools\` and set `adsb.decoder` to `dump1090` in `config\system.json` |
| **ntfy** app (phone) | Push alerts | App Store / Google Play, free, no account |

`C:\ufodap\tools\` is not part of the repository; UFO DAP searches it (and its sub-folders, and PATH) for the
programs above. Stars, planets, the Moon and the online aircraft feed need nothing installed.

Online ADS-B needs **no API key and no account**. It uses the free community feed adsb.lol, with
airplanes.live as a backup, and sends the site position rounded to about 1 km.

## 2. The two SDR dongles

One dongle listens to aircraft (1090 MHz antenna), the other sweeps the RF spectrum (wideband antenna).

1. Plug in **both** dongles. If Windows has never used them: run Zadig → *Options → List All Devices* → pick **Bulk-In, Interface (Interface 0)**
   → driver **WinUSB** → *Replace Driver*. Repeat for the second dongle (it appears as a second entry).
2. In UFO DAP: *SETUP → RUN SETUP WIZARD → Sensors & Recording → AIRCRAFT → SDR DONGLE → DETECT DONGLES*.
   It lists each dongle with its number and serial, and tells you if a tool is missing from `tools\`.
3. Set **ADS-B dongle number** and **RF dongle number** to different dongles (default: RF = 0, ADS-B = 1).
   If you can't tell which is which, unplug one and press DETECT DONGLES again.
4. Choose **BOTH** for aircraft if the site has internet: the dongle gives instant local data, the online
   feed fills in aircraft your antenna can't see. The air-traffic table shows where each one came from (SDR / NET).

Aircraft decoding is built in: UFO DAP tunes the ADS-B dongle to 1090 MHz and decodes callsign, altitude,
position and speed itself. An aircraft appears once its position is known, a few seconds after it is first
heard. If you already run your own decoder (anything serving BaseStation data on port 30003), UFO DAP uses that instead.

If a dongle or tool is missing, the header chip turns red (`NO SDR`, `no feed`) and the pre-flight
check says why. UFO DAP never quietly swaps in simulated data when you asked for a real source.

## 3. First camera bring-up (single-camera mode)

Do steps 1–5 in daylight; step 6 needs the night sky.

1. **Camera web page first** (browser → the camera's IP):
   - give it a fixed IP address;
   - enable **ONVIF** and create an ONVIF user (recent Dahua firmware keeps ONVIF users separate);
   - main stream: **H.264** (not H.265, no "smart codec"), 25 or 30 fps, constant bit rate,
     I-frame interval = the frame rate (one per second). This keeps the video delay short and steady.
     On a wired network, use the camera's highest resolution and bit rate (the 5A825 does 4K at
     16,384 kbps). Over a wireless bridge, use 1080p at about 8 Mbit/s.
2. **Wizard → Mode:** Single camera. **Cameras:** SCAN NETWORK or type the IP, user and password, then TEST.
   The password is stored only in `config\system.json` on this PC (never in recordings or in git).
3. **Locations:** paste the camera's GPS position from a phone (decimal or degrees-minutes-seconds both work).
4. **Aim & Align → PREPARE THE CAMERA:** press **SKY MODE** (removes the camera's on-screen text, turns off its
   own auto-tracking, tours and idle moves). Point at something far away, **FOCUS ONCE**, then **LOCK FOCUS**
   so it doesn't hunt on a dark sky. **RESTORE CAMERA** undoes all of it. Each line reports ✓ / ✕ / not available.
5. **CALIBRATE:** aim at a scene with detail — a horizon with buildings or trees — and press **RUN CALIBRATION**.
   The camera moves by itself for about two minutes and measures its real field of view, zoom scale, pan/tilt
   direction, head speed, head lag and video delay. Review the numbers, then **USE THESE VALUES**.
   QUICK skips the zoom table. Nothing is saved until you accept.
6. **Align to north:** press **ALIGN FROM THE SUN / STARS**. By day (Sun 3–75° up, not behind cloud) the camera
   finds the Sun, centres it at wide angle for a few seconds, then looks away; this sets north, and level in the
   Sun's direction. On a clear night it recognises the bright stars and planets instead, which also measures any
   lean of the mount. At twilight neither works: wait. By hand: centre the Moon, or a bright star/planet from the
   list, zoom in, press ALIGN. Then point at the patch of sky to watch and **SET AS HOME**.
7. **Rehearse:** *SETUP → START REHEARSAL* runs the whole system on a simulated sky without touching your
   settings. Practise GO LIVE, SPAWN ANOMALY, END SESSION, the report. *END REHEARSAL* returns to the real camera.
8. **GO LIVE.** The pre-flight check lists anything that isn't ready.

### Tuning the follow on a real target

Track an airliner and watch **OFF CENTRE** on the target card:

| What you see | Change (SETUP → PTZ FOLLOW) |
|---|---|
| Target sits steadily behind centre along its path | raise **Feed-forward**; if still behind, re-run calibration (video delay) |
| Camera swings past and comes back, or wobbles | lower **Gain** |
| Smooth but slow to centre after lock | raise **Gain** a little |

A steady airliner should hold within a few percent of the view.

### If something misbehaves

*SETUP → DOWNLOAD DIAGNOSTICS* saves one zip with the logs, settings (passwords, PIN and push topic removed)
and live readings — video reconnects, control errors, head report rate, measured video delay.

## 4. Laptop on Wi-Fi with the cameras on a USB Ethernet adapter

The usual field layout: Wi-Fi gives the laptop internet (online aircraft, weather, satellite updates, push
alerts, phones for the remote view) and a USB Ethernet adapter goes to the PoE router or switch the cameras hang off.

- **The two networks must use different address ranges.** For example Wi-Fi on `192.168.100.x` and cameras on
  `192.168.1.x`. If the Wi-Fi you join is also `192.168.1.x`, Windows cannot tell them apart — change the camera
  network's range.
- **Keep internet on the Wi-Fi.** A PoE router that hands out addresses also announces itself as the way to the
  internet, and Windows prefers a cable over Wi-Fi. If the internet drops when you plug the cameras in, give the
  Ethernet adapter a fixed address with the gateway left blank: *Settings → Network → Ethernet → IP assignment →
  Edit → Manual → IPv4*, address `192.168.1.50`, mask `255.255.255.0`, gateway and DNS empty.
  A plain PoE switch (no router) needs this fixed address anyway, because nothing hands one out.
- **UFO DAP looks on every adapter.** SCAN NETWORK in the wizard probes both networks, and the camera is reached
  over the Ethernet side automatically.
- **Pre-flight tells you.** When anything needs the internet there is an *Internet* line; each camera has a
  *network link* line (reconnects, stalls).
- **Phone / tablet view:** the wizard lists one address per network. Phones on the Wi-Fi use the Wi-Fi one.
- **Power:** UFO DAP keeps the laptop awake while it runs. Still set *closing the lid → do nothing*, and in
  Device Manager untick *Allow the computer to turn off this device to save power* for the USB Ethernet adapter.

## 5. Second camera and two-site networking

Triangulation needs both cameras reachable from the one control PC.

- **Same network:** put both cameras on one subnet with different fixed IPs (e.g. 192.168.1.108 and .109).
- **Sites far apart:** a point-to-point wireless bridge pair (any 5 GHz outdoor bridge kit) or a fibre/ethernet
  run joins the remote camera to the PC's network; the bridge is invisible to UFO DAP.
- **Budget:** about 8 Mbit/s per camera at 1080p H.264, and under ~50 ms of link delay. Lower the camera's
  bit rate before lowering resolution.
- **Timing:** the PC timestamps both video streams itself, so the cameras' clocks don't matter. Run calibration
  on **each** camera — it measures that camera's own video delay over its own link.
- **Baseline:** the wizard shows the distance and bearing between sites and warns if they are too close
  for useful range measurements.
- The pre-flight check has a line per camera for the link (reconnects, stalls).

## 6. Phone / tablet view and push alerts

*SETUP → ALERTS · REMOTE VIEW.*

- **Push alerts:** NEW TOPIC, subscribe to that topic in the ntfy app, SEND TEST. Alerts are short text
  (camera, direction, classification) — never video or position. Treat the topic name like a password.
- **Remote view:** tick *Allow other devices*, set a PIN, restart UFO DAP once, allow it through Windows
  Firewall on **Private** networks (ports 8040 and 8041). Open the address shown (`http://<pc-ip>:8040/m`) on a
  phone or tablet on the same network. Remote devices can watch and add log notes; they cannot move cameras,
  change settings or go live.

## 7. On the night

- **TONES** and **VOICE** (header) are separate switches: alert tones for a new lock, an unidentified
  target, sharp turns, RF/sensor anomalies and lost video; spoken callouts add the camera and bearing.
  Turn VOICE off to keep the tones only.
- **NIGHT** turns the whole screen red to protect dark-adapted eyes.
- **WALL** opens a display-only window for a second screen or TV — drag it over and press F11.
- **END SESSION** writes a one-page session report (events with thumbnails, what was tracked, your notes)
  into the project folder; it's also listed under EVENTS.
- Recording stops opening new events when the disk falls below the reserve (default 2 GB) and says so.

## 8. What has only been proven in the simulator

These were built from documentation and tested against the simulated camera; expect to adjust them
on the first real session.

| Item | Risk | Where to look |
|---|---|---|
| Dahua SKY MODE / focus lock | Setting names differ between firmware versions; a line may say "not available" | Aim & Align panel shows each result |
| Calibration on real video | Needs a detailed scene; high zoom levels may be skipped on a plain sky | Calibration log lines |
| Dahua degree readout | If the camera doesn't report angles, the angle step is skipped and optics still run | Calibration log |
| Follow gains | Tuned on an ideal simulated head | Table above |
| Video delay default (0.3 s) | Real value depends on codec settings and network | Calibration measures it |
| RF sweep on a real dongle | Tested with a stand-in dongle only; levels are uncalibrated and a full 24–1700 MHz sweep takes several seconds | RF status line shows seconds per sweep |
| Built-in aircraft decoder | Checked against published reference messages and synthetic radio signals, not yet a live antenna | ADS-B status line shows messages per second; ONLINE or BOTH is the fallback |

## 9. The camera's sensor unit (Raspberry Pi)

The box mounted with the camera holds a GPS receiver, a magnetometer and motion sensors, and usually its own
RTL-SDR. UFO DAP reads it directly over the camera network (port 1500, no login).

- Needs three Python packages on the PC (`pyzmq msgpack msgpack-numpy`). The installer adds them.
- Setup → Sensors: press **FIND** next to *Camera sensor unit* (or type its address), then choose
  **SENSOR UNIT** for the sensor package and/or the RF spectrum.
- Setup → Location: **USE SENSOR UNIT GPS** fills in the site position once the unit has a fix. It needs a clear
  view of the sky for a few minutes after power-up; until then it reports "no GPS fix".
- The unit's radio covers about 6 MHz a second. Pick the band to watch: 100 MHz wide is one look every ~17 s,
  20 MHz every ~3 s. A full 24-1700 MHz sweep takes about five minutes and is not useful for alerts.
- Only one program can read the unit at a time. Close Mission Control while UFO DAP is using it.
- If nothing answers, the unit's own program is not running: power-cycle it and wait a minute or two.
