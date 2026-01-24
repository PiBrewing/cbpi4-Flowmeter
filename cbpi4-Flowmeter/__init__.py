# -*- coding: utf-8 -*-

import asyncio
import logging
import time
import lgpio

from cbpi.api import *
from cbpi.api import parameters, Property, action
from cbpi.api.step import StepResult, CBPiStep

logger = logging.getLogger(__name__)

# =========================================================
# DADOS DE FLUXO
# =========================================================
class FlowMeterData:
    MS_IN_A_SECOND = 1000.0
    SECONDS_IN_A_MINUTE = 60.0

    def __init__(self):
        self.last_click_ms = int(time.time() * self.MS_IN_A_SECOND)
        self.flow = 0.0      # L/s
        self.volume = 0.0   # L

    def update(self, now_ms, k_factor):
        delta = max(now_ms - self.last_click_ms, 1)

        if delta < 2000:  # ignora pausas longas
            freq = self.MS_IN_A_SECOND / delta
            self.flow = freq / (self.SECONDS_IN_A_MINUTE * k_factor)
            self.volume += self.flow * (delta / self.MS_IN_A_SECOND)

        self.last_click_ms = now_ms

    def reset(self):
        self.flow = 0.0
        self.volume = 0.0


# =========================================================
# FLOW SENSOR (VAZÃO / VOLUME)
# =========================================================
@parameters([
    Property.Select(label="GPIO", options=list(range(28))),
    Property.Select(label="Display", options=["Total volume", "Flow, unit/s"]),
    Property.Number(label="K-Factor (Hz)", configurable=True)
])
class FlowSensor(CBPiSensor):

    def __init__(self, cbpi, id, props):
        super().__init__(cbpi, id, props)

        self.gpio = int(self.props.get("GPIO", 23))
        self.display = self.props.get("Display", "Total volume")
        self.k_factor = float(self.props.get("K-Factor (Hz)", 7.5))

        self.value = 0.0
        self.last_tick = 0
        self.data = FlowMeterData()

        try:
            self.chip = lgpio.gpiochip_open(0)
            lgpio.gpio_claim_input(self.chip, self.gpio, lgpio.SET_PULL_UP)
            lgpio.gpio_claim_alert(self.chip, self.gpio, lgpio.FALLING_EDGE)
            lgpio.callback(self.chip, self.gpio, lgpio.FALLING_EDGE, self._callback)

            logger.info(f"FlowSensor ativo no GPIO {self.gpio}")

        except Exception as e:
            logger.error(f"Erro FlowSensor GPIO {self.gpio}: {e}")

    def _callback(self, chip, gpio, level, tick):
        # tick em nanosegundos
        if self.last_tick != 0:
            delta_ms = (tick - self.last_tick) / 1_000_000

            # filtro físico: ignora pulsos impossíveis (< 1 ms)
            if delta_ms < 1.0:
                return

        self.last_tick = tick
        now_ms = int(time.time() * FlowMeterData.MS_IN_A_SECOND)
        self.data.update(now_ms, self.k_factor)

    async def run(self):
        while self.running:
            if self.display == "Flow, unit/s":
                self.value = round(self.data.flow, 3)
            else:
                self.value = round(self.data.volume, 3)

            self.push_update(self.value)
            await asyncio.sleep(0.5)

    @action(key="Reset Sensor", parameters=[])
    async def Reset(self, **kwargs):
        self.data.reset()
        self.value = 0.0
        self.push_update(self.value)

    def get_state(self):
        return {"value": self.value}


# =========================================================
# VOLUME SENSOR (CONTADOR PURO)
# =========================================================
@parameters([
    Property.Select(label="GPIO", options=list(range(28))),
    Property.Number(label="impulsesPerVolumeUnit", configurable=True)
])
class VolumeSensor(CBPiSensor):

    def __init__(self, cbpi, id, props):
        super().__init__(cbpi, id, props)

        self.gpio = int(self.props.get("GPIO", 23))
        self.impulses_per_unit = float(self.props.get("impulsesPerVolumeUnit", 450))
        self.unit_per_impulse = 1.0 / self.impulses_per_unit

        self.value = 0.0
        self.impulses = 0
        self.last_tick = 0

        try:
            self.chip = lgpio.gpiochip_open(0)
            lgpio.gpio_claim_input(self.chip, self.gpio, lgpio.SET_PULL_UP)
            lgpio.gpio_claim_alert(self.chip, self.gpio, lgpio.FALLING_EDGE)
            lgpio.callback(self.chip, self.gpio, lgpio.FALLING_EDGE, self._callback)

            logger.info(f"VolumeSensor ativo no GPIO {self.gpio}")

        except Exception as e:
            logger.error(f"Erro VolumeSensor GPIO {self.gpio}: {e}")

    def _callback(self, chip, gpio, level, tick):
        if self.last_tick != 0:
            delta_ms = (tick - self.last_tick) / 1_000_000

            # filtro físico
            if delta_ms < 1.0:
                return

        self.last_tick = tick
        self.impulses += 1
        self.value = round(self.impulses * self.unit_per_impulse, 3)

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
# STEP POR VOLUME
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
            if self.get_sensor_value(self.sensor_id)["value"] >= self.target:
                break
            await asyncio.sleep(0.2)

        return StepResult.DONE

    async def on_stop(self):
        if self.actor:
            await self.actor_off(self.actor)


# =========================================================
# REGISTRO DO PLUGIN
# =========================================================
def setup(cbpi):
    cbpi.plugin.register("FlowSensor", FlowSensor)
    cbpi.plugin.register("VolumeSensor", VolumeSensor)
    cbpi.plugin.register("FlowStep", FlowStep)
