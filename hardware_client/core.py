"""Subtractive weighing logic independent of hardware and networking."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import logging
import math
import time


LOG = logging.getLogger(__name__)
EMPTY_G = 5.0
MIN_ITEM_WEIGHT_G = 15.0
MIN_CONSUMED_G = 1.0
SESSION_TIMEOUT_S = 45.0


@dataclass(frozen=True)
class Food:
    barcode: str
    name: str
    brand: str
    calories_per_100: float | None
    image_path: str | None = None


class WeighingSession:
    def __init__(self, complete, beep, clock=time.monotonic):
        self.complete = complete
        self.beep = beep
        self.clock = clock
        self.samples = deque(maxlen=8)
        self.state = "IDLE"
        self.food = None
        self.initial = None
        self.started = None

    def reset(self):
        self.state = "IDLE"
        self.food = None
        self.initial = None
        self.started = None
        self.samples.clear()

    def accept_food(self, food):
        if self.state != "IDLE":
            return False
        self.food = food
        self.started = self.clock()
        self.state = "WAIT_FOR_INITIAL"
        self.samples.clear()
        self.beep(1)
        LOG.info("Food selected: %s (%s)", food.name or "pending nutrition", food.barcode)
        return True

    def update(self, grams):
        if not math.isfinite(grams):
            raise ValueError("Scale returned a non-finite weight.")
        if self.state == "IDLE":
            return
        if self.expire():
            return
        self.samples.append(grams)
        stable = len(self.samples) == 8 and max(self.samples) - min(self.samples) <= 3.0
        if not stable:
            return
        weight = sum(self.samples) / len(self.samples)
        if self.state == "WAIT_FOR_INITIAL" and min(self.samples) > MIN_ITEM_WEIGHT_G:
            self.initial = weight
            self.state = "ITEM_ON_SCALE"
            self.samples.clear()
            self.beep(1)
            LOG.info("Initial weight: %.1f g; lift container to use food.", weight)
        elif self.state == "ITEM_ON_SCALE" and max(self.samples) < EMPTY_G:
            self.state = "WAIT_FOR_RETURN"
            self.samples.clear()
            LOG.info("Container removed; waiting for return.")
        elif self.state == "WAIT_FOR_RETURN" and min(self.samples) > EMPTY_G:
            consumed = round(self.initial - weight, 1)
            if consumed > MIN_CONSUMED_G:
                self.complete(self.food, consumed)
                self.beep(2)
                LOG.info("Recorded %.1f g consumed.", consumed)
            else:
                LOG.warning("No food taken; measurement discarded (%.1f g).", consumed)
            self.reset()

    def expire(self):
        if self.state != "IDLE" and self.clock() - self.started >= SESSION_TIMEOUT_S:
            LOG.warning("Weighing session timed out.")
            self.reset()
            return True
        return False
