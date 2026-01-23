# -*- coding: utf-8 -*-

import asyncio
import logging
import time
import lgpio

from cbpi.api import *
from cbpi.api import parameters, Property, action
from cbpi.api.step import StepResult, CBPiStep
from cbpi.api.timer import Timer
from cbpi.api.dataclasses import NotificationType

logger = logging.getLogger(__name__)

# =========================================================
# FLOW METER CORE
# =========================================================
class FlowMeterData:
    SECONDS_IN_A_MINUTE = 60
    MS_IN_A_SECOND = 1000.0

    def __init__(self):
        self.lastClick = int(time.time() * self.MS_IN_A_SECOND)
        self.flow = 0.0
        self.pour = 0.0

    def update(self, currentTime, hertz):
        delta = max(currentTime - self.lastClick, 1)
        if delta < 1000:
            freq = self.MS_IN_A_SECOND / delta
            self.flow = freq / (self.SECONDS_IN_A_MINUTE * hertz)
            self.pour += self.flow * (delta / self.MS_IN_A_SECOND)
        self.lastClick = currentTime

    def clear(self):
        self.flow = 0.0
        self.pour = 0.0

# =========================================================
# FLOW SENSOR
# =========================================================
@parameters([
    Property.Select(label="GPIO", options=list(range(28)), default=23),
    Property.Select(label="Display", options=["Total volume", "Flow, unit/s"]),
    Property.Number(label="Hertz", configurable=True, default=7.5),
    Property.Number(label="Debounce (ms)", configurable=True, default=2)
])
class FlowSensor(CBPiSensor):

    def __init__(self, cbpi, id, props):
        super().__init__(cbpi, id, props)

        self.value = 0.0
        self.gpio = int(self.props.get("GPIO", 23))
        self.display = self.props.get("Display", "Total volume")
        self.hertz = float(self.props.get("Hertz", 7.5))
        self.debounce_ms = float(self.props.get("Debounce (ms)", 2))

        self.last_tick = 0
        self.data = FlowMeterData()

        try:
            self.chip = lgpio.gpiochip_open(0)
            lgpio.gpio_claim_input(self.chip, self.gpio, lgpio.SET_PULL_UP)
            lgpio.gpio_claim_alert(self.chip, self.gpio, lgpio.FALLING_EDGE)
            lgpio.callback(self.chip, self.gpio, lgpio.FALLING_EDGE, self._callback)
            logger.info(f"FlowSensor ativo no GPIO {self.gpio}")
        except Exception as e:
            logger.error(f"FlowSensor GPIO {self.gpio}: {e}")

    def _callback(self, chip, gpio, level, tick):
        # debounce por tempo (tick em ns)
        if self.last_tick != 0:
            delta_ms = (tick - self.last_tick) / 1_000_000
            if delta_ms < self.debounce_ms:
                return
        self.last_tick = tick

        now = int(time.time() * FlowMeterData.MS_IN_A_SECOND)
        self.data.update(now, self.hertz)

    async def run(self):
        while self.running:
            if self.display == "Flow, unit/s":
                self.value = round(self.data.flow, 3)
            else:
                self.value = round(self.data.pour, 3)
            self.push_update(self.value)
            await asyncio.sleep(0.5)

    @action(key="Reset Sensor", parameters=[])
    async def Reset(self, **kwargs):
        self.data.clear()
        self.value = 0.0
        self.push_update(self.value)

    def get_state(self):
        return {"value": self.value}

# =========================================================
# VOLUME SENSOR
# =========================================================
@parameters([
    Property.Select(label="GPIO", options=list(range(28)), default=23),
    Property.Number(label="impulsesPerVolumeUnit", configurable=True, default=450),
    Property.Number(label="Debounce (ms)", configurable=True, default=2)
])
class VolumeSensor(CBPiSensor):

    def __init__(self, cbpi, id, props):
        super().__init__(cbpi, id, props)

        self.value = 0.0
        self.impulses = 0
        self.gpio = int(self.props.get("GPIO", 23))
        self.IperU = float(self.props.get("impulsesPerVolumeUnit", 450))
        self.UnitPerI = 1.0 / self.IperU
        self.debounce_ms = float(self.props.get("Debounce (ms)", 2))

        self.last_tick = 0

        try:
            self.chip = lgpio.gpiochip_open(0)
            lgpio.gpio_claim_input(self.chip, self.gpio, lgpio.SET_PULL_UP)
            lgpio.gpio_claim_alert(self.chip, self.gpio, lgpio.FALLING_EDGE)
            lgpio.callback(self.chip, self.gpio, lgpio.FALLING_EDGE, self._callback)
            logger.info(f"VolumeSensor ativo no GPIO {self.gpio}")
        except Exception as e:
            logger.error(f"VolumeSensor GPIO {self.gpio}: {e}")

    def _callback(self, chip, gpio, level, tick):
        if self.last_tick != 0:
            delta_ms = (tick - self.last_tick) / 1_000_000
            if delta_ms < self.debounce_ms:
                return
        self.last_tick = tick

        self.impulses += 1
        self.value = round(self.impulses * self.UnitPerI, 3)

    async def run(self):
        while self.running:
            self.push_update(self.value)
            await asyncio.sleep(0.5)

    @action(key="Reset Sensor", parameters=[])
    async def Reset(self, **kwargs):
        self.impulses = 0
        self.value = 0.0
        self.push_update(self.value)

    def get_state(self):
        return {"value": self.value}

# =========================================================
# FLOW STEP
# =========================================================
@parameters([
    Property.Number(label="Volume", configurable=True),
    Property.Actor(label="Actor"),
    Property.Sensor(label="Sensor"),
    Property.Select(label="Reset", options=["Yes", "No"])
])
class FlowStep(CBPiStep):

    async def on_start(self):
        self.target = float(self.props.get("Volume", 0))
        self.sensor_id = self.props.get("Sensor")
        self.sensor = self.get_sensor(self.sensor_id)
        self.actor = self.props.get("Actor")
        self.reset = self.props.get("Reset", "Yes")

        if self.reset == "Yes":
            await self.sensor.instance.Reset()

        if self.actor:
            await self.actor_on(self.actor)

    async def run(self):
        while self.running:
            value = self.get_sensor_value(self.sensor_id)["value"]
            if value >= self.target:
                break
            await asyncio.sleep(0.2)
        return StepResult.DONE

    async def on_stop(self):
        if self.actor:
            await self.actor_off(self.actor)

# =========================================================
# PLUGIN REGISTRATION
# =========================================================
def setup(cbpi):
    cbpi.plugin.register("FlowSensor", FlowSensor)
    cbpi.plugin.register("VolumeSensor", VolumeSensor)
    cbpi.plugin.register("FlowStep", FlowStep)
