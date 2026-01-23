# -*- coding: utf-8 -*-
import asyncio
import logging
import time
import json
from cbpi.api import *
from cbpi.api.base import CBPiBase
from cbpi.api import parameters, Property, action
from cbpi.api.step import StepResult, CBPiStep
from cbpi.api.timer import Timer
from cbpi.api.dataclasses import NotificationType
from cbpi.api.config import ConfigType

# ---- lgpio setup ----
import lgpio

logger = logging.getLogger(__name__)

# Helper function para configurar GPIO
def claim_gpio_input(gpio):
    chip = lgpio.gpiochip_open(0)
    try:
        lgpio.gpio_claim_input(chip, gpio, lgpio.SET_PULL_UP)
    except lgpio.error as e:
        logger.error(f"Erro ao configurar GPIO {gpio}: {e}")
        raise
    return chip

# ---- Classe para debounce virtual ----
class DebounceCallback:
    def __init__(self, callback, debounce_ms=20):
        self.callback = callback
        self.debounce_ms = debounce_ms
        self.last_tick = 0

    def __call__(self, chip, gpio, level, tick):
        current_tick = tick
        if current_tick - self.last_tick >= self.debounce_ms * 1000:  # lgpio tick em microssegundos
            self.last_tick = current_tick
            self.callback(chip, gpio, level, tick)

# ---- Configuração do plugin ----
class Flowmeter_Config(CBPiExtension):
    def __init__(self, cbpi):
        self.cbpi = cbpi
        self._task = asyncio.create_task(self.init_sensor())

    async def init_sensor(self):
        plugin = await self.cbpi.plugin.load_plugin_list("cbpi4-Flowmeter")
        self.version = plugin[0].get("Version", "0.0.0")
        self.name = plugin[0].get("Name", "cbpi4-Flowmeter")

        self.flowmeter_update = self.cbpi.config.get(self.name + "_update", None)
        unit = self.cbpi.config.get("flowunit", None)

        if unit is None or self.flowmeter_update != self.version:
            try:
                await self.cbpi.config.add("flowunit", "L", type=ConfigType.SELECT,
                                           description="Flowmeter unit", source=self.name,
                                           options=[{"label": "L", "value": "L"},
                                                    {"label": "gal(us)", "value": "gal(us)"},
                                                    {"label": "gal(uk)", "value": "gal(uk)"},
                                                    {"label": "qt", "value": "qt"}])
            except Exception as e:
                logger.warning(f"Unable to update config: {e}")

        if self.flowmeter_update != self.version:
            try:
                await self.cbpi.config.add(self.name + "_update", self.version,
                                           type=ConfigType.STRING, description="Flowmeter Plugin Version",
                                           source='hidden')
            except Exception as e:
                logger.warning(f"Unable to update config version: {e}")

# ---- Classe FlowMeterData ----
class FlowMeterData():
    SECONDS_IN_A_MINUTE = 60
    MS_IN_A_SECOND = 1000.0

    def __init__(self):
        self.clicks = 0
        self.lastClick = int(time.time() * self.MS_IN_A_SECOND)
        self.clickDelta = 0
        self.hertz = 0.0
        self.flow = 0.0
        self.pour = 0.0
        self.enabled = True

    def update(self, currentTime, hertzProp):
        self.clicks += 1
        self.clickDelta = max((currentTime - self.lastClick), 1)
        if self.enabled and self.clickDelta < 1000:
            self.hertz = self.MS_IN_A_SECOND / self.clickDelta
            self.flow = self.hertz / (self.SECONDS_IN_A_MINUTE * hertzProp)
            self.pour += self.flow * (self.clickDelta / self.MS_IN_A_SECOND)
        self.lastClick = currentTime

    def clear(self):
        self.pour = 0
        return str(self.pour)

# ---- Sensor MQTT ----
@parameters([Property.Text(label="Topic", configurable=True, description="MQTT FlowSensor Topic"),
             Property.Text(label="PayloadDictionary", configurable=True, default_value="",
                           description="Where to find msg in payload, leave blank for raw payload"),
             Property.Text(label="ResetTopic", configurable=True, description="MQTT FlowSensor Reset Topic")])
class MQTTFlowSensor(CBPiSensor):
    def __init__(self, cbpi, id, props):
        super(MQTTFlowSensor, self).__init__(cbpi, id, props)
        self.Topic = self.props.get("Topic", None)
        self.payload_text = self.props.get("PayloadDictionary", None)
        if self.payload_text:
            self.payload_text = self.payload_text.split('.')
        self.mqtt_task = self.cbpi.satellite.subcribe(self.Topic, self.on_message)
        self.value: float = 999
        self.ResetTopic = self.props.get("ResetTopic", None)

    @action(key="Reset Sensor", parameters=[])
    async def Reset(self, **kwargs):
        await self.reset()
        print("RESET FLOWSENSOR")

    async def on_message(self, message):
        val = json.loads(message)
        try:
            if self.payload_text:
                for key in self.payload_text:
                    val = val.get(key, None)
            if isinstance(val, (int, float, str)):
                self.value = float(val)
                self.log_data(self.value)
                self.push_update(self.value)
        except Exception as e:
            logging.info(f"MQTT Sensor Error {e}")

    async def run(self):
        while self.running:
            await asyncio.sleep(1)

    async def reset(self):
        logging.info("Reset MQTTFlowsensor")
        logging.info(self.ResetTopic)
        await self.cbpi.satellite.publish(self.ResetTopic, json.dumps({}), True)
        return "Ok"

    def get_state(self):
        return dict(value=self.value)

# ---- Sensor Flow ----
@parameters([Property.Select(label="GPIO", options=list(range(28)), description="GPIO que será usado pelo sensor de fluxo"),
             Property.Select(label="Display", options=["Total volume", "Flow, unit/s"], description="O que mostrar"),
             Property.Number(label="Hertz", configurable=True, description="Calibrar frequência do sensor (Hz, padrão 7.5)")])
class FlowSensor(CBPiSensor):
    def __init__(self, cbpi, id, props):
        super(FlowSensor, self).__init__(cbpi, id, props)
        self.value = 0
        self.fms = dict()
        self.gpio = self.props.get("GPIO", 23)  # padrão 23
        self.sensorShow = self.props.get("Display", "Total volume")
        self.hertzProp = self.props.get("Hertz", 7.5)

        try:
            self.chip = claim_gpio_input(self.gpio)
            lgpio.gpio_claim_alert(self.chip, self.gpio, lgpio.FALLING_EDGE)
            lgpio.callback(self.chip, self.gpio, lgpio.FALLING_EDGE,
                            DebounceCallback(self.doAClick, debounce_ms=20))
            self.fms[self.gpio] = FlowMeterData()
        except Exception as e:
            logger.error(f"Erro ao inicializar FlowSensor GPIO {self.gpio}: {e}")

    @action(key="Reset Sensor", parameters=[])
    async def Reset(self, **kwargs):
        self.reset()
        print("RESET FLOWSENSOR")

    def get_unit(self):
        unit = self.cbpi.config.get("flowunit", "L")
        if self.sensorShow == "Flow, unit/s":
            unit += "/s"
        return unit

    def doAClick(self, chip, gpio, level, tick):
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
        return round(inputFlow, 2)

    async def run(self):
        while self.running:
            if self.sensorShow == "Total volume":
                flow = self.fms[self.gpio].pour
            else:
                flow = self.fms[self.gpio].flow
            self.value = float(self.convert(flow))
            self.push_update(self.value)
            await asyncio.sleep(1)

    def getValue(self):
        return self.convert(self.fms[self.gpio].pour)

    def reset(self):
        self.fms[self.gpio].clear()
        return "Ok"

    def get_state(self):
        return dict(value=self.value)

# ---- Sensor Volume ----
@parameters([Property.Select(label="GPIO", options=list(range(28)), description="GPIO que será usado pelo sensor de volume"),
             Property.Number(label="impulsesPerVolumeUnit", configurable=True, description="Impulsos por unidade de volume")])
class VolumeSensor(CBPiSensor):
    def __init__(self, cbpi, id, props):
        super(VolumeSensor, self).__init__(cbpi, id, props)
        self.value = 0
        self.impulses = 0
        self.liter = 0
        self.gpio = self.props.get("GPIO", 23)
        self.IperL = self.props.get("impulsesPerVolumeUnit", 450)
        self.LperI = 1.0 / float(self.IperL)
        try:
            self.chip = claim_gpio_input(self.gpio)
            lgpio.gpio_claim_alert(self.chip, self.gpio, lgpio.FALLING_EDGE)
            lgpio.callback(self.chip, self.gpio, lgpio.FALLING_EDGE,
                            DebounceCallback(self.impulseDetected, debounce_ms=20))
        except Exception as e:
            logger.error(f"Erro ao inicializar VolumeSensor GPIO {self.gpio}: {e}")

    @action(key="Reset Sensor", parameters=[])
    async def Reset(self, **kwargs):
        self.reset()

    @action(key="Fake Impulse", parameters=[])
    async def fakeImpulse(self, **kwargs):
        self.impulseDetected(None, None, None, None)

    def impulseDetected(self, chip, gpio, level, tick):
        self.impulses += 1
        self.liter = round(self.LperI * self.impulses, 3)
        self.value = self.liter

    async def run(self):
        while self.running:
            self.log_data(self.value)
            self.push_update(self.value)
            await asyncio.sleep(1)

    def reset(self):
        self.impulses = 0
        self.liter = 0
        self.value = 0
        self.push_update(self.value)
        return "Ok"

    def get_state(self):
        return dict(value=self.value)

# ---- Flow Step ----
@parameters([Property.Number(label="Volume", description="Volume limite para o passo", configurable=True),
             Property.Actor(label="Actor", description="Ator para controlar fluxo"),
             Property.Sensor(label="Sensor"),
             Property.Select(label="Reset", options=["Yes","No"], description="Resetar sensor ao terminar")])
class FlowStep(CBPiStep):
    async def on_timer_done(self, timer):
        self.cbpi.notify(self.name,
                         f'Step finished. Transferred {round(self.current_volume,2)} {self.unit}.',
                         NotificationType.SUCCESS)
        if self.resetsensor == "Yes":
            self.sensor.instance.reset()
        if self.actor is not None:
            await self.actor_off(self.actor)
        await self.next()

    async def on_timer_update(self, timer, seconds):
        await self.push_update()

    async def on_start(self):
        self.unit = self.cbpi.config.get("flowunit", "L")
        self.actor = self.props.get("Actor", None)
        self.target_volume = float(self.props.get("Volume", 0))
        self.flowsensor = self.props.get("Sensor", None)
        self.sensor = self.get_sensor(self.flowsensor)
        self.resetsensor = self.props.get("Reset", "Yes")
        self.sensor.instance.reset()
        if self.timer is None:
            self.timer = Timer(1, on_update=self.on_timer_update, on_done=self.on_timer_done)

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

# ---- Setup plugin ----
def setup(cbpi):
    cbpi.plugin.register("FlowStep", FlowStep)
    cbpi.plugin.register("VolumeSensor", VolumeSensor)
    cbpi.plugin.register("FlowSensor", FlowSensor)
    cbpi.plugin.register("Flowmeter_Config", Flowmeter_Config)
    if str(cbpi.static_config.get("mqtt", False)).lower() == "true":
        cbpi.plugin.register("MQTTFlowSensor", MQTTFlowSensor)
