# -*- coding: utf-8 -*-

import asyncio
import time
import json
import logging

from cbpi.api import *
from cbpi.api.config import ConfigType
from cbpi.api.step import StepResult, CBPiStep
from cbpi.api.timer import Timer
from cbpi.api.dataclasses import NotificationType
from cbpi.api import parameters, Property, action

logger = logging.getLogger(__name__)

# ================= GPIO (lgpio) =================

try:
    import lgpio
    GPIO_CHIP = lgpio.gpiochip_open(0)
except Exception as e:
    logger.error(f"lgpio not available: {e}")
    lgpio = None
    GPIO_CHIP = None


# ================= CONFIG EXTENSION =================

class Flowmeter_Config(CBPiExtension):

    def __init__(self, cbpi):
        self.cbpi = cbpi
        asyncio.create_task(self.init_sensor())

    async def init_sensor(self):
        plugin = await self.cbpi.plugin.load_plugin_list("cbpi4-flowmeter")
        self.version = plugin[0].get("Version", "0.0.0")
        self.name = plugin[0].get("Name", "cbpi4-flowmeter")

        unit = self.cbpi.config.get("flowunit", None)

        if unit is None:
            await self.cbpi.config.add(
                "flowunit",
                "L",
                type=ConfigType.SELECT,
                description="Flowmeter unit",
                source=self.name,
                options=[
                    {"label": "L", "value": "L"},
                    {"label": "gal(us)", "value": "gal(us)"},
                    {"label": "gal(uk)", "value": "gal(uk)"},
                    {"label": "qt", "value": "qt"}
                ]
            )

        await self.cbpi.config.add(
            self.name + "_update",
            self.version,
            type=ConfigType.STRING,
            description="Flowmeter Plugin Version",
            source="hidden"
        )


# ================= FLOW DATA =================

class FlowMeterData:
    MS = 1000.0
    SEC = 60.0

    def __init__(self):
        self.last = int(time.time() * self.MS)
        self.flow = 0.0
        self.volume = 0.0

    def update(self, now, hertz_prop):
        delta = max(now - self.last, 1)
        hz = self.MS / delta
        flow_lps = hz / (self.SEC * hertz_prop)
        self.volume += flow_lps * (delta / self.MS)
        self.flow = flow_lps
        self.last = now

    def reset(self):
        self.flow = 0.0
        self.volume = 0.0


# ================= FLOW SENSOR =================

@parameters([
    Property.Select(label="GPIO", options=list(range(28))),
    Property.Select(label="Display", options=["Total volume", "Flow, unit/s"]),
    Property.Number(label="Hertz", configurable=True, default_value=7.5)
])
class FlowSensor(CBPiSensor):

    def __init__(self, cbpi, id, props):
        super().__init__(cbpi, id, props)

        self.loop = asyncio.get_running_loop()
        self.gpio = int(self.props.get("GPIO"))
        self.display = self.props.get("Display")
        self.hertz = float(self.props.get("Hertz"))
        self.data = FlowMeterData()
        self.value = 0.0

        if lgpio:
            lgpio.gpio_claim_input(
                GPIO_CHIP,
                self.gpio,
                lgpio.SET_PULL_UP
            )

            lgpio.gpio_claim_alert(
                GPIO_CHIP,
                self.gpio,
                lgpio.FALLING_EDGE,
                self._gpio_callback
            )

    def _gpio_callback(self, chip, gpio, level, tick):
        asyncio.run_coroutine_threadsafe(
            self._process_pulse(tick),
            self.loop
        )

    async def _process_pulse(self, tick):
        now = int(tick / 1000)  # lgpio tick é em nanossegundos
        self.data.update(now, self.hertz)

    def get_unit(self):
        unit = self.cbpi.config.get("flowunit", "L")
        return unit + "/s" if self.display == "Flow, unit/s" else unit

    def _convert(self, value):
        unit = self.cbpi.config.get("flowunit", "L")
        if unit == "gal(us)":
            value *= 0.264172
        elif unit == "gal(uk)":
            value *= 0.219969
        elif unit == "qt":
            value *= 1.056688
        return round(value, 2)

    async def run(self):
        while self.running:
            if self.display == "Flow, unit/s":
                self.value = self._convert(self.data.flow)
            else:
                self.value = self._convert(self.data.volume)

            self.push_update(self.value)
            await asyncio.sleep(1)

    def reset(self):
        self.data.reset()
        self.value = 0.0

    async def on_stop(self):
        if lgpio:
            lgpio.gpio_free(GPIO_CHIP, self.gpio)

    def get_state(self):
        return dict(value=self.value)


# ================= VOLUME SENSOR =================

@parameters([
    Property.Select(label="GPIO", options=list(range(28))),
    Property.Number(label="impulsesPerVolumeUnit", configurable=True, default_value=450)
])
class VolumeSensor(CBPiSensor):

    def __init__(self, cbpi, id, props):
        super().__init__(cbpi, id, props)

        self.loop = asyncio.get_running_loop()
        self.gpio = int(self.props.get("GPIO"))
        self.ipl = float(self.props.get("impulsesPerVolumeUnit"))
        self.volume = 0.0
        self.value = 0.0

        if lgpio:
            lgpio.gpio_claim_input(
                GPIO_CHIP,
                self.gpio,
                lgpio.SET_PULL_UP
            )

            lgpio.gpio_claim_alert(
                GPIO_CHIP,
                self.gpio,
                lgpio.FALLING_EDGE,
                self._gpio_callback
            )

    def _gpio_callback(self, chip, gpio, level, tick):
        asyncio.run_coroutine_threadsafe(
            self._pulse(),
            self.loop
        )

    async def _pulse(self):
        self.volume += 1.0 / self.ipl
        self.value = round(self.volume, 3)

    async def run(self):
        while self.running:
            self.push_update(self.value)
            await asyncio.sleep(1)

    def reset(self):
        self.volume = 0.0
        self.value = 0.0

    async def on_stop(self):
        if lgpio:
            lgpio.gpio_free(GPIO_CHIP, self.gpio)

    def get_state(self):
        return dict(value=self.value)


# ================= FLOW STEP =================

@parameters([
    Property.Number(label="Volume"),
    Property.Actor(label="Actor"),
    Property.Sensor(label="Sensor"),
    Property.Select(label="Reset", options=["Yes", "No"])
])
class FlowStep(CBPiStep):

    async def on_start(self):
        self.unit = self.cbpi.config.get("flowunit", "L")
        self.target = float(self.props.get("Volume"))
        self.sensor_id = self.props.get("Sensor")
        self.sensor = self.get_sensor(self.sensor_id)
        self.actor = self.props.get("Actor")
        self.reset_sensor = self.props.get("Reset") == "Yes"

        if self.reset_sensor:
            self.sensor.instance.reset()

        if self.actor:
            await self.actor_on(self.actor)

    async def run(self):
        while self.running:
            vol = self.get_sensor_value(self.sensor_id).get("value", 0)
            self.summary = f"Volume: {vol} {self.unit}"
            self.push_update()

            if vol >= self.target:
                break

            await asyncio.sleep(0.2)

        return StepResult.DONE

    async def on_stop(self):
        if self.actor:
            await self.actor_off(self.actor)


# ================= REGISTER =================

def setup(cbpi):
    cbpi.plugin.register("FlowSensor", FlowSensor)
    cbpi.plugin.register("VolumeSensor", VolumeSensor)
    cbpi.plugin.register("FlowStep", FlowStep)
    cbpi.plugin.register("Flowmeter_Config", Flowmeter_Config)
