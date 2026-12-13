# ScaleCentric

A simple, single-user food diary. Look up a barcode using the Open Food Facts
product database, scan it with your camera, or enter a food manually. Entries
are saved in a local SQLite database. Python serves the app and makes product
requests; no Python packages are needed.

## Run

Requires Python 3.9 or newer:

```sh
python3 app.py
```

Open <http://localhost:8000>. Press Ctrl+C to stop the server. Your diary is
stored in `diary.sqlite3` next to the app; back up this file to keep your data.

The server listens only on this computer by default. Camera access requires
permission and a secure context: `localhost` works on the computer itself,
while a phone accessing a server on another device generally needs **HTTPS**.
The app has no accounts, authentication, or built-in HTTPS; do not expose it
to the internet or an untrusted network. A phone can use it at localhost if the
app runs on the phone, or through an appropriately secured private HTTPS setup.
Manual barcode entry works without a camera.
When scanning, use good light and hold the camera steady with only one barcode
in view. Move closer or farther away until the bars are in focus. The app
waits for repeated matching readings and checks the barcode's check digit.
Compare the displayed number with the package before tapping **Look up**;
you can correct it or enter it manually if necessary.
The app requests continuous autofocus when the browser and camera expose it.
Otherwise the camera uses its default focus behavior; browser and device
support varies.
If the browser offers more than one camera, use the **Camera** selector while
scanning to try another lens. Your choice is saved in this browser on this
device. Without a saved choice, the app prefers a camera labelled "camera 0"
if available; otherwise it uses the browser's rear-camera default. Camera
labels and available lenses depend on the browser and device, so camera 0 is
not guaranteed to be the best lens. Choosing **Automatic** uses the browser's
default instead.

The camera scanner loads the pinned [ZXing browser library](https://github.com/zxing-js/browser)
library from jsDelivr, so an internet connection is needed for scanning as well
as product lookup. Camera images are processed in the browser, not sent to
this app's server. The CDN may receive standard connection information. Barcode
lookups are sent to Open Food Facts.

Open Food Facts is a community-maintained database, not an AI nutrition service.
Its data can be incomplete or incorrect: check the package label, especially
when accuracy matters. Values are calculated from calories per 100 g (or
100 ml for liquids); enter the amount in the matching unit shown on the label.
Products without a calorie value can be entered manually. Open Food Facts data
is available under the [ODbL](https://opendatacommons.org/licenses/odbl/1.0/);
see its [terms of use](https://world.openfoodfacts.org/terms-of-use).

## Test

```sh
python3 -m unittest discover -s tests -v
```

Open `tests/scanner.html` in a browser to run the scanner validation and
simulated scan tests. Testing a real camera still requires a secure context.

## Raspberry Pi scale

The optional `hardware_client` runs on a Raspberry Pi 4 with Raspberry Pi OS
Bookworm. It scans a barcode with Camera Module 3, weighs the container before
and after use, and sends the difference to the existing diary. Run this app's
backend on the Pi too, or supply an accessible private backend URL with
`--backend` (or `SCALECENTRIC_BACKEND`). The backend currently listens only on
localhost and has no authentication; use a private HTTPS proxy such as
Tailscale Serve for a separate Pi and do not expose it publicly.

**Electrical safety:** Connect the HX711 VCC to **3.3 V, never 5 V**, so its
data output is safe for the Pi. Connect HX711 GND to ground, DOUT to BCM 5
(pin 29), and SCK to BCM 6 (pin 31). The active-low button connects BCM 27
(pin 13) to ground (pin 14); the app enables its pull-up. The buzzer is
controlled by BCM 17 (pin 11): use a correctly rated 3.3 V-compatible driver
or transistor circuit, and never connect a 5 V signal or an excessive load
directly to a GPIO pin. Check the actual load-cell and buzzer datasheets before
wiring; wire colours and current requirements can vary.

### Install on the Pi

Install the system `picamera2`, `libcamera`, `gpiozero` and `lgpio` Python
packages and the native HX711 library. The
[HX711 library instructions](https://github.com/endail/hx711#build-and-install)
cover the native `libhx711` and `liblgpio` prerequisites. Then create a
virtual environment with access to the Pi's system camera packages:

```sh
python3 -m venv --system-site-packages .venv
.venv/bin/python -m pip install -r hardware_client/requirements-pi.txt
```

The HX711 Python package links to native libraries and may need a compiler and
development headers on 64-bit Pi OS. Follow its
[installation instructions](https://github.com/endail/hx711-rpi-py#install)
if a prebuilt package is unavailable. The Pi dependencies and real hardware
have not yet been verified on this setup.

With the platform empty, calibrate using an accurately known weight, then start
the backend and the hardware client in separate terminals:

```sh
.venv/bin/python -m hardware_client --calibrate --reference-grams 500
python3 app.py
.venv/bin/python -m hardware_client
```

Replace `500` with the actual reference weight in grams. By default the camera
uses continuous macro autofocus; for a fixed mount, use for example
`--lens-position 5.0`. Aim at one barcode, scan with the scale empty, then
place the full container, lift it, and return it within 45 seconds. The client
uses eight stable readings per weighing step and logs only differences above
1 g. The button cancels and **tares at the current load**; remove everything
before pressing it when you want an empty-scale zero. Verify readings against
known weights before relying on them.

Without a Pi, run the real backend and use `python3 -m hardware_client --mock`.
Enter commands such as `barcode 3017620422003`, `weight 200`, `weight 0`,
`weight 150`, `tare`, or `quit`, waiting for the beep messages between stages.
`MOCK_HARDWARE=true` also enables mock mode.

Completed entries are saved in `hardware_client/data/outbox.sqlite3` before
delivery. If the backend is offline at delivery, the client retries when it
returns; the backend uses an idempotency key to prevent duplicate diary entries.
Product lookup itself requires a reachable backend. The backend has **no OCR
endpoint**: an unknown barcode or missing nutrition is held for manual review
and, on the Pi, a local image is saved under `hardware_client/data/pending_images/`.
No image is uploaded and a nutrition label alone cannot currently start a
session. List and resolve pending entries with:

```sh
python3 -m hardware_client --list-pending
python3 -m hardware_client --resolve ENTRY_ID --name "Food name" --calories 200 --brand "Brand"
```

Calories are per 100 g; the running client sends resolved entries. Entries
rejected by the backend are retained as `blocked` and require inspection.
Back up the data directory, including calibration and queued entries; protect
it as private data because it can contain photos. The diary database should
also be backed up. The client and backend must both be updated for safe retries.
