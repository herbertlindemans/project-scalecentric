"""Run with python -m hardware_client."""

import argparse
import logging
import math
import os
from pathlib import Path
import queue
import re
import threading
import time
import uuid

from .backend import Backend, BackendUnavailable, Outbox
from .core import EMPTY_G, Food, WeighingSession
from .devices import CameraScanner, MockCamera, MockControls, MockScale, PiControls, ScaleSensor


LOG = logging.getLogger(__name__)
BARCODE = re.compile(r"^[0-9]{8,14}$")


def scanner_loop(camera, backend, data_dir, enabled, stop, results, generation):
    while not stop.is_set():
        if not enabled.wait(0.2):
            continue
        if stop.is_set():
            return
        token = generation[0]
        try:
            barcode = camera.scan()
            if barcode and BARCODE.fullmatch(barcode):
                enabled.clear()
                if token != generation[0] or stop.is_set():
                    continue
                product = backend.lookup(barcode)
                if token != generation[0] or stop.is_set():
                    continue
                image_path = None
                if product is None or not product["name"].strip() or product["calories_per_100"] is None:
                    photo = data_dir / "pending_images" / f"{uuid.uuid4()}.jpg"
                    photo.parent.mkdir(parents=True, exist_ok=True)
                    camera.capture(photo)
                    if photo.exists():
                        image_path = str(photo)
                    LOG.warning("No complete nutrition for %s; saved as pending, not OCR-processed.", barcode)
                food = Food(barcode, product["name"] if product else "", product["brand"] if product else "",
                            product["calories_per_100"] if product else None, image_path)
                results.put((token, food))
        except BackendUnavailable as error:
            LOG.warning("Food lookup unavailable: %s", error)
            stop.wait(2)
        except (OSError, RuntimeError, ValueError) as error:
            LOG.exception("Camera or scanner failed.")
            results.put((token, error))
            return
        stop.wait(0.2)


def mock_input(scale, camera, cancel, stop):
    print("Mock commands: barcode 3017620422003 | weight 200 | tare | quit", flush=True)
    while not stop.is_set():
        try:
            line = input("> ").strip()
        except EOFError:
            stop.set()
            break
        command, _, value = line.partition(" ")
        if command == "barcode" and BARCODE.fullmatch(value):
            camera.barcodes.put(value)
        elif command == "weight":
            try:
                grams = float(value)
                if not math.isfinite(grams) or not -1000 <= grams <= 6000:
                    raise ValueError
                scale.grams = grams
            except ValueError:
                print("Enter a finite weight between -1000 and 6000 g.", flush=True)
        elif command == "tare":
            cancel.set()
        elif command == "quit":
            stop.set()
        else:
            print("Unknown command or invalid barcode.", flush=True)


def run(scale, camera, controls, backend, outbox, data_dir, cancel, stop):
    enabled = threading.Event()
    generation = [0]
    results = queue.Queue()
    session = WeighingSession(outbox.add, controls.beep)
    worker = threading.Thread(target=scanner_loop,
                              args=(camera, backend, data_dir, enabled, stop, results, generation),
                              daemon=True, name="camera")
    outbox.start()
    worker.start()
    LOG.info("Ready. Scan a barcode with an empty scale.")
    try:
        while not stop.is_set():
            if cancel.is_set():
                cancel.clear()
                enabled.clear()
                generation[0] += 1
                session.reset()
                scale.tare()
                LOG.info("Session cancelled and scale tared.")
            session.expire()
            grams = scale.sample()
            if grams is not None:
                session.update(grams)
                if session.state == "IDLE" and grams < EMPTY_G:
                    enabled.set()
                else:
                    enabled.clear()
            try:
                token, result = results.get_nowait()
            except queue.Empty:
                pass
            else:
                if isinstance(result, Exception):
                    raise RuntimeError(f"Scanner stopped: {result}") from result
                if token == generation[0] and session.accept_food(result):
                    enabled.clear()
                    generation[0] += 1
            stop.wait(0.1)
    finally:
        stop.set()
        enabled.set()
        worker.join(timeout=8)
        outbox.close()
        if worker.is_alive():
            LOG.error("Camera worker did not stop; camera cleanup may be incomplete.")


def main():
    parser = argparse.ArgumentParser(description="ScaleCentric Raspberry Pi hardware client")
    parser.add_argument("--mock", action="store_true", default=os.environ.get("MOCK_HARDWARE", "").lower() == "true")
    parser.add_argument("--calibrate", action="store_true")
    parser.add_argument("--reference-grams", type=float, help="Known calibration weight in grams")
    parser.add_argument("--backend", default=os.environ.get("SCALECENTRIC_BACKEND", "http://127.0.0.1:8000"))
    parser.add_argument("--data-dir", type=Path, default=Path(__file__).resolve().parent / "data")
    parser.add_argument("--lens-position", type=float, help="Fixed focus in diopters; default is continuous macro AF")
    parser.add_argument("--list-pending", action="store_true", help="List queued and unresolved entries")
    parser.add_argument("--resolve", metavar="ID", help="Supply nutrition for a pending entry")
    parser.add_argument("--name", help="Food name for --resolve")
    parser.add_argument("--brand", default="", help="Optional brand for --resolve")
    parser.add_argument("--calories", type=float, help="Calories per 100 g for --resolve")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.lens_position is not None and (not math.isfinite(args.lens_position) or args.lens_position < 0):
        parser.error("--lens-position must be a non-negative finite number")
    if args.calibrate and (args.reference_grams is None or not math.isfinite(args.reference_grams) or args.reference_grams <= 0):
        parser.error("--calibrate requires a positive --reference-grams")
    if args.calibrate and args.mock:
        parser.error("Calibration requires a real scale; mock mode uses grams directly")
    if args.resolve and (not args.name or args.calories is None):
        parser.error("--resolve requires --name and --calories")
    args.data_dir = args.data_dir.expanduser().resolve()
    args.data_dir.mkdir(parents=True, exist_ok=True)
    backend = Backend(args.backend)
    outbox = Outbox(args.data_dir / "outbox.sqlite3", backend)
    if args.list_pending:
        for key, created, status, payload, error in outbox.list_pending():
            print(f"{key}  {created}  {status}  {payload}" + (f"  {error}" if error else ""))
        return
    if args.resolve:
        outbox.resolve(args.resolve, args.name, args.calories, args.brand)
        print("Entry is ready to send when the client is running.")
        return
    if args.calibrate:
        scale = ScaleSensor(args.data_dir / "calibration.json", calibration_required=False)
        try:
            scale.calibrate(args.reference_grams)
            print("Calibration saved.")
        finally:
            scale.close()
        return
    cancel, stop = threading.Event(), threading.Event()
    scale = MockScale() if args.mock else ScaleSensor(args.data_dir / "calibration.json")
    try:
        camera = MockCamera() if args.mock else CameraScanner(args.lens_position)
        try:
            controls = MockControls() if args.mock else PiControls(cancel)
            try:
                if args.mock:
                    threading.Thread(target=mock_input, args=(scale, camera, cancel, stop), daemon=True).start()
                run(scale, camera, controls, backend, outbox, args.data_dir, cancel, stop)
            finally:
                controls.close()
        finally:
            camera.close()
    finally:
        scale.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        LOG.info("Stopped.")
