"""Actions for controlling reader LEDs, buzzer and outputs."""

from __future__ import annotations

import osdp
import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr

from .const import DOMAIN, reader_identifier

SERVICE_SET_LED = "set_led"
SERVICE_BEEP = "beep"
SERVICE_SET_OUTPUT = "set_output"

ATTR_COLOR = "color"
ATTR_OFF_COLOR = "off_color"
ATTR_ON_TIME = "on_time"
ATTR_OFF_TIME = "off_time"
ATTR_DURATION = "duration"
ATTR_LED_NUMBER = "led_number"
ATTR_REPEAT = "repeat"
ATTR_OUTPUT = "output"
ATTR_STATE = "state"

LED_COLORS = {
    "off": osdp.LEDColor.Black,
    "red": osdp.LEDColor.Red,
    "green": osdp.LEDColor.Green,
    "amber": osdp.LEDColor.Amber,
    "blue": osdp.LEDColor.Blue,
    "magenta": osdp.LEDColor.Magenta,
    "cyan": osdp.LEDColor.Cyan,
    "white": osdp.LEDColor.White,
}

# OSDP timings are in units of 100 ms. Blink on/off phases and buzzer timings
# are one byte; LED and output timers are two bytes.
_MAX_PHASE_TICKS = 0xFF
_MAX_TIMER_TICKS = 0xFFFF
_MAX_MS = _MAX_PHASE_TICKS * 100
_MAX_DURATION_S = _MAX_TIMER_TICKS / 10

_TIME_MS = vol.All(vol.Coerce(int), vol.Range(min=0, max=_MAX_MS))
_DURATION_S = vol.All(vol.Coerce(float), vol.Range(min=0.1, max=_MAX_DURATION_S))

SET_LED_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(ATTR_COLOR): vol.In(LED_COLORS),
        vol.Optional(ATTR_OFF_COLOR, default="off"): vol.In(LED_COLORS),
        vol.Optional(ATTR_ON_TIME, default=0): _TIME_MS,
        vol.Optional(ATTR_OFF_TIME, default=0): _TIME_MS,
        vol.Optional(ATTR_DURATION): _DURATION_S,
        vol.Optional(ATTR_LED_NUMBER, default=0): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=255)
        ),
    }
)

BEEP_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Optional(ATTR_ON_TIME, default=500): vol.All(
            vol.Coerce(int), vol.Range(min=100, max=_MAX_MS)
        ),
        vol.Optional(ATTR_OFF_TIME, default=0): _TIME_MS,
        vol.Optional(ATTR_REPEAT, default=1): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=255)
        ),
    }
)

SET_OUTPUT_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Optional(ATTR_OUTPUT, default=0): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=255)
        ),
        vol.Required(ATTR_STATE): cv.boolean,
        vol.Optional(ATTR_DURATION): _DURATION_S,
    }
)


def _ticks(ms: float, limit: int = _MAX_PHASE_TICKS) -> int:
    return max(0, min(limit, round(ms / 100)))


def _timer_ticks(seconds: float) -> int:
    return max(1, _ticks(seconds * 1000, _MAX_TIMER_TICKS))


def _resolve(hass: HomeAssistant, device_id: str):
    """Return (hub, address) for a reader device id."""
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="unknown_device",
            translation_placeholders={"device_id": device_id},
        )
    entry = hass.config_entries.async_get_entry(device.config_entry_id)
    if entry is not None and entry.domain == DOMAIN:
        if entry.state is not ConfigEntryState.LOADED:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="not_loaded"
            )
        hub = entry.runtime_data.hub
        for reader in hub.readers:
            if reader_identifier(entry.entry_id, reader.address) in device.identifiers:
                return hub, reader.address
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="not_a_reader",
        translation_placeholders={"device_id": device_id},
    )


async def _submit(hass: HomeAssistant, device_id: str, command: osdp.Command) -> None:
    hub, address = _resolve(hass, device_id)
    coordinator = hub.entry.runtime_data.coordinator
    if coordinator.data is None or address not in coordinator.data.online:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="reader_offline",
            translation_placeholders={"address": str(address)},
        )
    ok = await hass.async_add_executor_job(hub.submit_command, address, command)
    if not ok:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="command_failed",
            translation_placeholders={"address": str(address)},
        )


async def _async_set_led(call: ServiceCall) -> None:
    data = call.data
    colors = {
        "on_color": LED_COLORS[data[ATTR_COLOR]],
        "off_color": LED_COLORS[data[ATTR_OFF_COLOR]],
    }
    on_count = _ticks(data[ATTR_ON_TIME])
    off_count = _ticks(data[ATTR_OFF_TIME])
    if not on_count and not off_count:
        # Steady colour: OSDP expresses this as on_count > 0 and off_count == 0.
        on_count = 1

    if ATTR_DURATION in data:
        # Temporary state, reverts to the permanent state when the timer expires.
        command = osdp.commands.LED(
            led_number=data[ATTR_LED_NUMBER],
            temporary=osdp.commands.TemporaryLEDParams(
                control_code=osdp.TemporaryLEDControlCode.Set,
                on_count=on_count,
                off_count=off_count,
                timer_count=_timer_ticks(data[ATTR_DURATION]),
                **colors,
            ),
        )
    else:
        command = osdp.commands.LED(
            led_number=data[ATTR_LED_NUMBER],
            permanent=osdp.commands.PermanentLEDParams(
                control_code=osdp.PermanentLEDControlCode.Set,
                on_count=on_count,
                off_count=off_count,
                **colors,
            ),
        )
    await _submit(call.hass, data[ATTR_DEVICE_ID], command)


async def _async_beep(call: ServiceCall) -> None:
    data = call.data
    command = osdp.commands.Buzzer(
        control_code=osdp.BuzzerControlCode.DefaultTone,
        on_count=max(1, _ticks(data[ATTR_ON_TIME])),
        off_count=_ticks(data[ATTR_OFF_TIME]),
        rep_count=data[ATTR_REPEAT],
    )
    await _submit(call.hass, data[ATTR_DEVICE_ID], command)


async def _async_set_output(call: ServiceCall) -> None:
    data = call.data
    state: bool = data[ATTR_STATE]
    if ATTR_DURATION in data:
        # Switch for the duration, then revert.
        control_code = (
            osdp.OutputControlCode.TemporaryOn
            if state
            else osdp.OutputControlCode.TemporaryOff
        )
        timer = _timer_ticks(data[ATTR_DURATION])
    else:
        # Switch permanently, cancelling any running timer.
        control_code = (
            osdp.OutputControlCode.PermanentOn
            if state
            else osdp.OutputControlCode.PermanentOff
        )
        timer = 0
    command = osdp.commands.Output(
        output_no=data[ATTR_OUTPUT], control_code=control_code, timer_count=timer
    )
    await _submit(call.hass, data[ATTR_DEVICE_ID], command)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the integration's actions."""
    hass.services.async_register(DOMAIN, SERVICE_SET_LED, _async_set_led, SET_LED_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_BEEP, _async_beep, BEEP_SCHEMA)
    hass.services.async_register(
        DOMAIN, SERVICE_SET_OUTPUT, _async_set_output, SET_OUTPUT_SCHEMA
    )
