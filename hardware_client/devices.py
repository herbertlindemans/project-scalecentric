"""Hardware adapters. Imports requiring Raspberry Pi hardware are lazy."""

import json
import math
import os
from pathlib import Path
import queue
import tempfile


def save_calibration(path, offset, factor):
    if not math.isfinite(offset) or not math.isfinite(factor) or factor == 0:
        raise ValueError("Calibration requires a finite offset and non-zero factor.")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as file:
            name = file.name
            json.dump({"offset": offset, "calibration_factor": factor}, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


class ScaleSensor:
    def __init__(self, path, calibration_required=True):
        from HX711 import Options, SimpleHX711

        self.Options = Options
        self.path = Path(path)
        self.offset = 0.0
        self.factor = 1.0
        if calibration_required:
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                self.offset = float(data["offset"])
                self.factor = float(data["calibration_factor"])
                if not math.isfinite(self.offset) or not math.isfinite(self.factor) or self.factor == 0:
                    raise ValueError("Invalid calibration values.")
            except (OSError, KeyError, TypeError, ValueError) as error:
                raise RuntimeError(f"Invalid or missing calibration at {self.path}; run --calibrate: {error}") from error
        self.hx = SimpleHX711(5, 6, 1, 0)

    def sample(self):
        if not self.hx.isReady():
            return None
        raw = float(self.hx.read(self.Options(1)))
        return (raw - self.offset) / self.factor

    def tare(self):
        self.offset = float(self.hx.read(self.Options(8)))
        save_calibration(self.path, self.offset, self.factor)

    def calibrate(self, reference_grams):
        input("Empty the scale, then press Enter: ")
        offset = float(self.hx.read(self.Options(15)))
        input(f"Place the {reference_grams:g} g reference weight on the scale, then press Enter: ")
        raw = float(self.hx.read(self.Options(15)))
        factor = (raw - offset) / reference_grams
        save_calibration(self.path, offset, factor)
        self.offset, self.factor = offset, factor

    def close(self):
        self.hx.disconnect()


class CameraScanner:
    def __init__(self, lens_position=None):
        import zxingcpp
        from libcamera import controls
        from picamera2 import Picamera2

        self.zxingcpp = zxingcpp
        self.camera = Picamera2()
        try:
            self.camera.configure(self.camera.create_preview_configuration(main={"size": (1280, 720), "format": "RGB888"}))
            self.camera.start()
            if lens_position is None:
                settings = {"AfMode": controls.AfModeEnum.Continuous, "AfRange": controls.AfRangeEnum.Macro}
            else:
                settings = {"AfMode": controls.AfModeEnum.Manual, "LensPosition": lens_position}
            self.camera.set_controls(settings)
        except Exception:
            self.camera.close()
            raise

    def scan(self):
        image = self.camera.capture_array("main")
        for result in self.zxingcpp.read_barcodes(image):
            if result.text.isascii() and result.text.isdigit() and 8 <= len(result.text) <= 14:
                return result.text
        return None

    def capture(self, path):
        config = self.camera.create_still_configuration(main={"size": (2304, 1296)})
        self.camera.switch_mode_and_capture_file(config, str(path))

    def close(self):
        self.camera.close()


class PiControls:
    def __init__(self, cancel_event):
        from gpiozero import Button, Buzzer
        from gpiozero.pins.lgpio import LGPIOFactory

        self.factory = LGPIOFactory()
        try:
            self.buzzer = Buzzer(17, pin_factory=self.factory)
            self.button = Button(27, pull_up=True, bounce_time=0.1, pin_factory=self.factory)
            self.button.when_pressed = cancel_event.set
        except Exception:
            if hasattr(self, "buzzer"):
                self.buzzer.close()
            self.factory.close()
            raise

    def beep(self, count):
        self.buzzer.beep(on_time=0.08, off_time=0.12, n=count, background=True)

    def close(self):
        self.button.close()
        self.buzzer.close()
        self.factory.close()


class MockScale:
    def __init__(self):
        self.grams = 0.0
        self.offset = 0.0

    def sample(self):
        return self.grams - self.offset

    def tare(self):
        self.offset = self.grams

    def close(self):
        pass


class MockCamera:
    def __init__(self):
        self.barcodes = queue.Queue()

    def scan(self):
        try:
            return self.barcodes.get_nowait()
        except queue.Empty:
            return None

    def capture(self, path):
        # No camera image exists in mock mode.
        return None

    def close(self):
        pass


class MockControls:
    def beep(self, count):
        print(f"BEEP x{count}", flush=True)

    def close(self):
        pass
