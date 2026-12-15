# ScaleCentric

A simple, single-user food diary. Look up a barcode using the Open Food Facts
product database, scan it with your camera, or enter a food manually. Entries
are saved in a local SQLite database. FastAPI and Uvicorn serve the app, and
Python makes product requests.

## Run

Requires Python 3.9 or newer:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python app.py
```

Open <http://localhost:8000>. Press Ctrl+C to stop the server. Your diary is
stored in `diary.sqlite3` next to the app; back up this file to keep your data.

Authentication is enabled for local runs too. On startup, the app prints a
generated administrator email and password. Set stable local credentials
instead:

```sh
AUTH_ENABLED=true BASIC_USERNAME=admin BASIC_PASSWORD='your-password' \
  SESSION_SECRET='a-long-random-value' .venv/bin/python app.py
```

Set `AUTH_ENABLED=false` only for explicitly non-authenticated local testing.

The server listens only on this computer by default. Camera access requires
permission and a secure context: `localhost` works on the computer itself,
while a phone accessing a server on another device generally needs **HTTPS**.
Authentication is enabled by default. Set a stable username and password or
use the generated local password printed at startup. A phone accessing the
server on another device needs HTTPS. Do not expose an unauthenticated app
to an untrusted network.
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
.venv/bin/python -m unittest discover -s tests -v
```

Open `tests/scanner.html` in a browser to run the scanner validation and
simulated scan tests. Testing a real camera still requires a secure context.

## Container and AWS Fargate

The image serves the frontend and API together. Keeping them in one container
avoids a second service and cross-origin configuration; the frontend and
backend can be separated later if they need independent deployments or scaling.
The image contains only the web app, not the Pi client or your local diary.
It uses SQLite by default for local/container runs and PostgreSQL when
`DATABASE_URL` or `DB_HOST`, `DB_NAME`, `DB_USER`, and `DB_PASSWORD` are set.

Try it locally with Docker:

```sh
docker build -t scalecentric:latest .
docker volume create scalecentric-data
docker run --rm -p 127.0.0.1:8000:8000 \
  -v scalecentric-data:/data scalecentric:latest
```

Open <http://localhost:8000>. Entries are stored in the named volume, which
remains after the container stops. This is a new, empty database; your existing
`diary.sqlite3` is not included in the image. Back up the volume too.

The image runs as UID and GID `10001` and listens on port `8000`. Its
`DATABASE_PATH` defaults to `/data/diary.sqlite3`; the containing directory
must already exist and be writable by that user. `HOST` defaults to `0.0.0.0`
in the container and `PORT` defaults to `8000`. When running `python3 app.py`
directly, the defaults remain `127.0.0.1:8000` and `diary.sqlite3` beside
the app. These settings can be overridden with environment variables.

For example, after installing and configuring the AWS CLI and Docker, create
an ECR repository and push an x86-64 image (choose the same region for ECR
and your ECS service):

```sh
REGION=eu-west-1
ACCOUNT_ID=123456789012
REPOSITORY="$ACCOUNT_ID.dkr.ecr.$REGION.amazonaws.com/scalecentric"

aws ecr create-repository --repository-name scalecentric --region "$REGION"
aws ecr get-login-password --region "$REGION" | docker login \
  --username AWS --password-stdin "$ACCOUNT_ID.dkr.ecr.$REGION.amazonaws.com"
docker build --platform linux/amd64 -t "$REPOSITORY:latest" .
docker push "$REPOSITORY:latest"
```

Replace the example account and region. Create the repository only once.
Set the Fargate task architecture to `X86_64`; if using ARM64, build a
`linux/arm64` image instead and select `ARM64`.

**Fargate storage and safety:** Container storage is ephemeral. A task restart
or deployment will lose the diary unless `/data` is backed by persistent
storage. For a small, single-task deployment, an EFS access point can provide
that storage, but SQLite on a network filesystem has
[locking and reliability caveats](https://www.sqlite.org/useovernet.html).
Validate the setup and backups before relying on it; for a production or
multi-instance service, migrate to a server database such as PostgreSQL
instead. Do not run multiple tasks against this SQLite file.

For EFS, use Linux Fargate platform version 1.4.0 or later. Create an EFS
access point that enforces UID and GID `10001` and has a writable root
directory, and configure mount targets and security groups to allow NFS
port 2049 from the task. The task role needs the EFS client mount and write
permissions when IAM authorization is enabled. In the ECS task definition,
the relevant fields look like this (replace the IDs and image):

```json
{
  "volumes": [{
    "name": "diary-data",
    "efsVolumeConfiguration": {
      "fileSystemId": "fs-REPLACE",
      "transitEncryption": "ENABLED",
      "authorizationConfig": {"accessPointId": "fsap-REPLACE", "iam": "ENABLED"}
    }
  }],
  "containerDefinitions": [{
    "name": "scalecentric",
    "image": "ACCOUNT.dkr.ecr.REGION.amazonaws.com/scalecentric:latest",
    "essential": true,
    "portMappings": [{"containerPort": 8000, "protocol": "tcp"}],
    "mountPoints": [{"sourceVolume": "diary-data", "containerPath": "/data", "readOnly": false}]
  }]
}
```

Add these fields to a complete Fargate task definition with CPU, memory,
network mode and execution/task roles. Set desired count to **1**, disable
autoscaling, and configure rolling deployments with minimum healthy percent
`0` and maximum percent `100` to prevent overlapping tasks. Deployments
therefore have downtime. Plan and test consistent SQLite backups, including
the EFS volume; do not simply copy a database while it is being written.

The application requires authentication by default. ECS loads credentials from
Secrets Manager. Restrict access with security groups and terminate HTTPS at a
trusted load balancer or proxy for phone camera
access. For an ALB, use port `8000` and health-check path `/`. The task also
needs outbound HTTPS access to Open Food Facts (and access to ECR and any
configured logging service); private subnets need appropriate NAT or VPC
endpoints. The browser independently needs access to jsDelivr for scanning.

For a complete PostgreSQL/RDS, Secrets Manager, ECR, ECS Fargate, and ALB
deployment, use the companion
[terraform-aws-project-scalecentric](https://github.com/herbertlindemans/terraform-aws-project-scalecentric)
repository. Its `deploy.sh` builds and pushes the current application image,
registers a new ECS task definition, and redeploys the service.

## Raspberry Pi scale

The optional `hardware_client` runs on a Raspberry Pi 4 with Raspberry Pi OS
Bookworm. It scans a barcode with Camera Module 3, weighs the container before
and after use, and sends the difference to the existing diary. Run this app's
backend on the Pi too, or supply an accessible private backend URL with
`--backend` (or `SCALECENTRIC_BACKEND`). Authentication is enabled by default.
For a remote authenticated backend, set `SCALECENTRIC_USERNAME` and
`SCALECENTRIC_PASSWORD`. Use HTTPS for remote access.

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
.venv/bin/python -m pip install -r requirements.txt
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
.venv/bin/python app.py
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

Without a Pi, run the real backend and use `.venv/bin/python -m hardware_client --mock`.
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
