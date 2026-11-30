"""Adapter unplug / replug on a real libosdp bus thread.

libosdp's own ``osdp.SerialChannel`` raises serial errors into the library,
which kills its bus thread for good. The integration's channel must instead
swallow them and let the coordinator reopen the port, after which libosdp
carries on using it. This drives the real ControlPanel thread (no stub), so a
libosdp release that changes this behaviour fails here.
"""

from __future__ import annotations

from collections.abc import Callable
import time
from unittest.mock import MagicMock, patch

import serial

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

BUS_TIMEOUT = 20  # libosdp polls an absent reader only every few seconds


def _wait(cond: Callable[[], bool], timeout: float = BUS_TIMEOUT) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def _working_port() -> MagicMock:
    port = MagicMock()
    port.read.return_value = b""
    port.write.side_effect = len
    return port


async def test_adapter_unplug_and_replug(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    ports: list[MagicMock] = []
    plugged_in = True

    def open_port(*args, **kwargs):
        if not plugged_in:
            raise serial.SerialException("could not open port: No such device")
        ports.append(_working_port())
        return ports[-1]

    with (
        patch("custom_components.osdp.hub.serial.Serial", side_effect=open_port),
        patch("custom_components.osdp.hub._vendor_name", return_value="Test"),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        hub = config_entry.runtime_data.hub
        coordinator = config_entry.runtime_data.coordinator
        bus_thread = hub.cp.thread
        state_id = "binary_sensor.front_door_bus_serial_connection"
        try:
            assert bus_thread is not None and bus_thread.is_alive()
            first = ports[0]
            assert await hass.async_add_executor_job(
                _wait, lambda: first.write.call_count > 0
            ), "libosdp never wrote to the port"

            # Pull the adapter: every I/O call now fails.
            plugged_in = False
            first.read.side_effect = serial.SerialException("device disconnected")
            first.write.side_effect = serial.SerialException("[Errno 5] I/O error")
            assert await hass.async_add_executor_job(
                _wait, lambda: not hub.channel.is_open
            ), "channel did not notice the failure"

            await coordinator.async_refresh()  # reopen attempt fails
            await hass.async_block_till_done()
            assert hass.states.get(state_id).state == "off"
            # The serial error must not have reached libosdp.
            assert bus_thread.is_alive(), "libosdp's bus thread died"

            # Plug it back in: the next poll reopens it and libosdp uses it.
            plugged_in = True
            await coordinator.async_refresh()
            await hass.async_block_till_done()
            assert hass.states.get(state_id).state == "on"
            assert len(ports) == 2
            second = ports[1]
            assert await hass.async_add_executor_job(
                _wait, lambda: second.write.call_count > 0
            ), "libosdp did not resume on the reopened port"
            assert bus_thread.is_alive()
            assert hub.cp.thread is bus_thread  # same bus, no reload needed
        finally:
            assert await hass.config_entries.async_unload(config_entry.entry_id)
            await hass.async_block_till_done()
        assert not bus_thread.is_alive()
