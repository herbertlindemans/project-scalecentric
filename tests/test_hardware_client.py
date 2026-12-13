import json
from pathlib import Path
import queue
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch
from urllib.error import URLError

import app
from hardware_client.backend import Backend, Outbox
from hardware_client.__main__ import run, scanner_loop
from hardware_client.core import Food, WeighingSession
from hardware_client.devices import MockCamera, MockScale, ScaleSensor, save_calibration


FOOD = Food("3017620422003", "Example", "Brand", 200)


class WeighingTests(unittest.TestCase):
    def setUp(self):
        self.time = 0
        self.completed = []
        self.beeps = []
        self.session = WeighingSession(lambda food, amount: self.completed.append((food, amount)),
                                       self.beeps.append, lambda: self.time)

    def sample(self, weight, count=8):
        for _ in range(count):
            self.session.update(weight)

    def test_subtractive_workflow_and_stability(self):
        self.session.accept_food(FOOD)
        self.sample(200, 7)
        self.assertEqual(self.session.state, "WAIT_FOR_INITIAL")
        self.session.update(204)
        self.assertEqual(self.session.state, "WAIT_FOR_INITIAL")
        self.sample(200)
        self.assertEqual(self.session.state, "ITEM_ON_SCALE")
        self.sample(0)
        self.assertEqual(self.session.state, "WAIT_FOR_RETURN")
        self.sample(150)
        self.assertEqual(self.completed, [(FOOD, 50)])
        self.assertEqual(self.beeps, [1, 1, 2])
        self.assertEqual(self.session.state, "IDLE")

    def test_no_consumption_and_cancel_do_not_log(self):
        self.session.accept_food(FOOD)
        self.sample(100)
        self.sample(0)
        self.sample(99)
        self.assertEqual(self.completed, [])
        self.session.accept_food(FOOD)
        self.sample(100)
        self.session.reset()
        self.sample(0)
        self.sample(50)
        self.assertEqual(self.completed, [])

    def test_timeout_without_new_sensor_readings(self):
        self.session.accept_food(FOOD)
        self.sample(100)
        self.time = 45
        self.assertTrue(self.session.expire())
        self.assertEqual(self.session.state, "IDLE")

    def test_calibration_validation(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "calibration.json"
            save_calibration(path, -200, -2.5)
            self.assertEqual(json.loads(path.read_text()), {"offset": -200, "calibration_factor": -2.5})
            with self.assertRaises(ValueError):
                save_calibration(path, 0, 0)
            self.assertEqual(json.loads(path.read_text())["calibration_factor"], -2.5)

    def test_scale_uses_calibration_and_persists_tare(self):
        class FakeHX:
            def __init__(self, data, clock, factor, offset):
                self.pins = (data, clock)
                self.raw = -450

            def isReady(self):
                return True

            def read(self, options):
                return self.raw

            def disconnect(self):
                pass

        fake_module = types.SimpleNamespace(Options=lambda count: count, SimpleHX711=FakeHX)
        with tempfile.TemporaryDirectory() as temp, patch.dict("sys.modules", {"HX711": fake_module}):
            path = Path(temp) / "calibration.json"
            save_calibration(path, -200, -2.5)
            scale = ScaleSensor(path)
            self.assertEqual(scale.hx.pins, (5, 6))
            self.assertEqual(scale.sample(), 100)
            scale.tare()
            self.assertEqual(scale.sample(), 0)
            self.assertEqual(json.loads(path.read_text())["offset"], -450)
            scale.close()


class BackendIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.previous = app.DATABASE
        app.DATABASE = Path(cls.temp.name) / "server.sqlite3"
        app.init_db()
        cls.server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        app.DATABASE = cls.previous
        cls.temp.cleanup()

    def setUp(self):
        with app.connect() as db:
            db.execute("DELETE FROM entries")
            db.execute("DELETE FROM entry_requests")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.backend = Backend(f"http://127.0.0.1:{self.server.server_port}")
        self.outbox = Outbox(Path(self.tmp.name) / "queue.sqlite3", self.backend)

    def entries(self):
        with app.connect() as db:
            return db.execute("SELECT * FROM entries").fetchall()

    def test_queue_survives_offline_and_replays_without_duplicates(self):
        key = self.outbox.add(FOOD, 50)
        with patch("hardware_client.backend.urlopen", side_effect=URLError("offline")):
            self.outbox.flush()
        self.assertEqual(len(self.outbox.list_pending()), 1)
        payload = json.loads(self.outbox.list_pending()[0][3])["entry"]
        self.backend.send(payload, key)
        self.outbox.flush()
        self.assertEqual(len(self.entries()), 1)
        self.assertEqual(self.outbox.list_pending(), [])
        self.assertEqual(self.entries()[0]["calories"], 100)

    def test_pending_food_requires_manual_nutrition(self):
        key = self.outbox.add(Food("12345678", "", "", None, "/tmp/image.jpg"), 20)
        self.outbox.flush()
        self.assertEqual(len(self.entries()), 0)
        self.assertEqual(self.outbox.list_pending()[0][2], "needs_nutrition")
        with self.assertRaises(ValueError):
            self.outbox.resolve(key, "", 100, "")
        self.outbox.resolve(key, "Manual food", 250, "")
        self.outbox.flush()
        self.assertEqual(self.entries()[0]["calories"], 50)

    def test_lookup_contract_and_unknown(self):
        with patch("app.lookup_product", return_value={"barcode": FOOD.barcode, "name": FOOD.name,
                                                       "brand": FOOD.brand, "calories_per_100": 200}):
            self.assertEqual(self.backend.lookup(FOOD.barcode)["name"], "Example")
        with patch("app.lookup_product", return_value=None):
            self.assertIsNone(self.backend.lookup("12345678"))

    def test_complete_mock_scale_to_diary(self):
        scale, camera = MockScale(), MockCamera()
        cancel, stop = threading.Event(), threading.Event()
        beeps = []

        class Controls:
            def beep(self, count):
                beeps.append(count)

        def wait_until(predicate):
            deadline = time.monotonic() + 6
            while not predicate() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(predicate(), "Timed out waiting for mock workflow")

        product = {"barcode": FOOD.barcode, "name": FOOD.name, "brand": FOOD.brand,
                   "calories_per_100": FOOD.calories_per_100}
        with patch("app.lookup_product", return_value=product):
            worker = threading.Thread(target=run, args=(scale, camera, Controls(), self.backend,
                                                         self.outbox, Path(self.tmp.name), cancel, stop))
            worker.start()
            try:
                camera.barcodes.put(FOOD.barcode)
                wait_until(lambda: beeps == [1])
                scale.grams = 200
                wait_until(lambda: beeps == [1, 1])
                scale.grams = 0
                time.sleep(1.2)
                scale.grams = 150
                wait_until(lambda: len(self.entries()) == 1)
                self.assertEqual(self.entries()[0]["amount"], 50)
                self.assertEqual(self.entries()[0]["calories"], 100)
                self.assertEqual(beeps, [1, 1, 2])
            finally:
                stop.set()
                worker.join(timeout=10)
                self.assertFalse(worker.is_alive())

    def test_cancel_during_lookup_ignores_late_result(self):
        tared = threading.Event()

        class Scale(MockScale):
            def tare(self):
                super().tare()
                tared.set()

        scale, camera = Scale(), MockCamera()
        cancel, stop = threading.Event(), threading.Event()
        entered, release = threading.Event(), threading.Event()
        beeps = []

        class Controls:
            def beep(self, count):
                beeps.append(count)

        def delayed_lookup(barcode):
            entered.set()
            release.wait(5)
            return {"barcode": barcode, "name": FOOD.name, "brand": FOOD.brand,
                    "calories_per_100": FOOD.calories_per_100}

        with patch.object(self.backend, "lookup", side_effect=delayed_lookup):
            worker = threading.Thread(target=run, args=(scale, camera, Controls(), self.backend,
                                                         self.outbox, Path(self.tmp.name), cancel, stop))
            worker.start()
            try:
                camera.barcodes.put(FOOD.barcode)
                self.assertTrue(entered.wait(3))
                cancel.set()
                self.assertTrue(tared.wait(3))
                release.set()
                time.sleep(0.5)
                self.assertEqual(beeps, [])
                self.assertEqual(self.entries(), [])
            finally:
                release.set()
                stop.set()
                worker.join(timeout=10)
                self.assertFalse(worker.is_alive())

    def test_unknown_barcode_captures_image_for_manual_review(self):
        camera = MockCamera()
        camera.barcodes.put("12345678")
        enabled, stop = threading.Event(), threading.Event()
        enabled.set()
        results = queue.Queue()

        def capture(path):
            path.write_bytes(b"mock image")

        camera.capture = capture
        with patch.object(self.backend, "lookup", return_value=None):
            worker = threading.Thread(target=scanner_loop, args=(
                camera, self.backend, Path(self.tmp.name), enabled, stop, results, [0]))
            worker.start()
            try:
                _, food = results.get(timeout=3)
                self.assertIsNone(food.calories_per_100)
                self.assertTrue(Path(food.image_path).exists())
            finally:
                stop.set()
                enabled.set()
                worker.join(timeout=3)
                self.assertFalse(worker.is_alive())


if __name__ == "__main__":
    unittest.main()
