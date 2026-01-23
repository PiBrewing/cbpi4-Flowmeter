# -*- coding: utf-8 -*-
import asyncio
import logging
import time
import lgpio
from cbpi.api import *
from cbpi.api.base import CBPiBase
from cbpi.api import parameters, Property, action
from cbpi.api.step import StepResult, CBPiStep
from cbpi.api.timer import Timer
from cbpi.api.dataclasses import NotificationType

logger = logging.getLogger(__name__)

# -----------------------------
# FlowMeter data helper
# -----------------------------
class FlowMeterData():
    SECONDS_IN_A_MINUTE = 60
    MS_IN_A_SECOND = 1000.0

    def __init__(self):
        self.clicks = 0
        self.lastClick = int(time.time() * FlowMeterData.MS_IN_A_SECOND)
        self.clickDelta = 0
        self.hertz = 0.0
        self.flow = 0.0  # Liters/sec
        self.pour = 0.0  # Liters
        self.enabled = True

    def update(self, currentTime, hertzProp):
        self.clicks += 1
        self.clickDelta = max((currentTime - self.lastClick), 1)
        if self.enabled and self.clickDelta < 1000:
            self.hertz = FlowMeterData.MS_IN_A_SECOND / self.clickDelta
            self.flow = self.hertz / (FlowMeterData.SECONDS_IN_A_MINUTE * hertzProp)
            instPour = self.flow * (self.clickDelta / FlowMeterData.MS_IN_A_SECOND)
            self.pour += instPour
        self.lastClick = currentTime

    def clear(self):
        self.pour = 0.0
        return str(self.pour)

# -----------------------------
# FlowSensor plugin
# -----------------------------
@parameters([
    Property.Select(label="GPIO", options=list(range(28)), description="GPIO used by the FlowSensor"),
    Property.Select(label="Display", options=["Total volume", "Flow, unit/s"], description="Display total volume or flow rate"),
    Property.Number(label="Hertz", configurable=True, description="Calibration frequency for the flowmeter (default 7.5)")
])
class FlowSensor(CBPiSensor):
    def __init__(self, cbpi, id, props):
        super().__init__(cbpi, id, props)
        self.value = 0.0
        self.gpio = self.props.get("GPIO", 23)  # Default GPIO 23
        self.sensorShow = self.props.get("Display", "Total volume")
        self.hertzProp = self.props.get("Hertz", 7.5)
        self.fms = {}

        try:
            self.chip = lgpio.gpiochip_open(0)
            lgpio.gpio_claim_input(self.chip, self.gpio, lgpio.SET_PULL_UP)
            lgpio.gpio_claim_alert(self.chip, self.gpio, lgpio.FALLING_EDGE)
            lgpio.callback(self.chip, self.gpio, lgpio.FALLING_EDGE, self._doAClick)
            self.fms[self.gpio] = FlowMeterData()
        except lgpio.error as e:
            logger.error(f"LGPIO setup failed for GPIO {self.gpio}: {e}")

    def _doAClick(self, chip, gpio, level, tick):
        currentTime = int(time.time() * FlowMeterData.MS_IN_A_SECOND)
        self.fms[self.gpio].update(currentTime, float(self.hertzProp))

    def convert(self, inputFlow):
        unit = self.cbpi.config.get("flowunit", "L")
        if unit == "gal(us)":
            inputFlow *= 0.264172052
        elif unit == "gal(uk)":
            inputFlow *= 0.219969157
        elif unit == "qt":
            inputFlow *= 1.056688
        if self.sensorShow == "Flow, unit/s":
            return "{0:.2f}".format(inputFlow)
        return "{0:.2f}".format(inputFlow)

    async def run(self):
        while self.running:
            if self.sensorShow == "Total volume":
                flow = self.fms[self.gpio].pour
            else:
                flow = self.fms[self.gpio].flow
            self.value = float(self.convert(flow))
            self.push_update(self.value)
            await asyncio.sleep(1)

    @action(key="Reset Sensor", parameters=[])
    async def Reset(self, **kwargs):
        self.fms[self.gpio].clear()
        self.value = 0.0
        self.push_update(self.value)

    def get_state(self):
        return dict(value=self.value)

# -----------------------------
# VolumeSensor (impulse-based)
# -----------------------------
@parameters([
    Property.Select(label="GPIO", options=list(range(28)), description="GPIO used by the FlowSensor"),
    Property.Number(label="impulsesPerVolumeUnit", configurable=True, description="Impulses per unit volume")
])
class VolumeSensor(CBPiSensor):
    def __init__(self, cbpi, id, props):
        super().__init__(cbpi, id, props)
        self.value = 0.0
        self.impulses = 0
        self.liter = 0.0
        self.gpio = self.props.get("GPIO", 23)
        self.IperL = self.props.get("impulsesPerVolumeUnit", 450)
        self.LperI = 1.0 / self.IperL

        try:
            self.chip = lgpio.gpiochip_open(0)
            lgpio.gpio_claim_input(self.chip, self.gpio, lgpio.SET_PULL_UP)
            lgpio.gpio_claim_alert(self.chip, self.gpio, lgpio.FALLING_EDGE)
            lgpio.callback(self.chip, self.gpio, lgpio.FALLING_EDGE, self.impulseDetected)
        except lgpio.error as e:
            logger.error(f"LGPIO setup failed for GPIO {self.gpio}: {e}")

    def impulseDetected(self, chip, gpio, level, tick):
        self.impulses += 1
        self.liter = round(self.LperI * self.impulses, 3)
        self.value = self.liter

    async def run(self):
        while self.running:
            self.log_data(self.value)
            self.push_update(self.value)
            await asyncio.sleep(1)

    @action(key="Reset Sensor", parameters=[])
    async def Reset(self, **kwargs):
        self.reset()

    def reset(self):
        self.impulses = 0
        self.liter = 0
        self.value = 0
        self.push_update(self.value)

    def get_state(self):
        return dict(value=self.value)

# -----------------------------
# FlowStep for CraftBeerPi
# -----------------------------
@parameters([
    Property.Number(label="Volume", description="Volume limit for this step", configurable=True),
    Property.Actor(label="Actor", description="Actor to switch media flow on and off"),
    Property.Sensor(label="Sensor"),
    Property.Select(label="Reset", options=["Yes", "No"], description="Reset Flowmeter when done")
])
class FlowStep(CBPiStep):
    async def on_start(self):
        self.unit = self.cbpi.config.get("flowunit", "L")
        self.actor = self.props.get("Actor", None)
        self.target_volume = float(self.props.get("Volume", 0))
        self.flowsensor = self.props.get("Sensor", None)
        self.sensor = self.get_sensor(self.flowsensor)
        self.resetsensor = self.props.get("Reset", "Yes")
        self.sensor.instance.Reset()
        if self.timer is None:
            self.timer = Timer(1, on_update=self.on_timer_update, on_done=self.on_timer_done)

    async def on_timer_done(self, timer):
        self.cbpi.notify(self.name, f'Step finished. Transferred {round(self.current_volume,2)} {self.unit}.', NotificationType.SUCCESS)
        if self.resetsensor == "Yes":
            self.sensor.instance.Reset()
        if self.actor is not None:
            await self.actor_off(self.actor)
        await self.next()

    async def on_timer_update(self, timer, seconds):
        await self.push_update()

    async def run(self):
        if self.actor is not None:
            await self.actor_on(self.actor)
        while self.running:
            self.current_volume = self.get_sensor_value(self.flowsensor).get("value")
            await self.push_update()
            if self.current_volume >= self.target_volume and not self.timer.is_running:
                self.timer.start()
                self.timer.is_running = True
            await asyncio.sleep(0.2)
        return StepResult.DONE

    async def on_stop(self):
        if self.timer is not None:
            await self.timer.stop()
        if self.actor is not None:
            await self.actor_off(self.actor)
        await self.push_update()

# -----------------------------
# Plugin setup
# -----------------------------
def setup(cbpi):
    cbpi.plugin.register("FlowStep", FlowStep)
    cbpi.plugin.register("FlowSensor", FlowSensor)
    cbpi.plugin.register("VolumeSensor", VolumeSensor)
