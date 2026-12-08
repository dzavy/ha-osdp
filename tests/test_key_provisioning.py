"""Secure channel key setup against a real libosdp reader.

A libosdp PeripheralDevice stands in for the reader, wired to the
integration's serial port in memory, so the integration's real ControlPanel
installs keys with osdp_KEYSET exactly as it would on a bus.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
import threading
import time
from unittest.mock import patch

import osdp
import pytest

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.osdp.const import (
    CONF_BAUDRATE,
    CONF_PORT,
    CONF_READERS,
    CONF_SCBK,
    DOMAIN,
)

BUS_TIMEOUT = 20


class _Pipe:
    def __init__(self) -> None:
        self.buf: deque[int] = deque()
        self.lock = threading.Lock()

    def take(self, n: int) -> bytes:
        with self.lock:
            return bytes(self.buf.popleft() for _ in range(min(n, len(self.buf))))

    def put(self, data: bytes) -> int:
        with self.lock:
            self.buf.extend(data)
        return len(data)


class _PDChannel(osdp.Channel):
    def __init__(self, rx: _Pipe, tx: _Pipe) -> None:
        self.rx, self.tx = rx, tx

    def read(self, max_bytes: int) -> bytes:
        return self.rx.take(max_bytes)

    def write(self, buf: bytes) -> int:
        return self.tx.put(buf)

    def flush(self) -> None:
        pass


class _Bus:
    """The reader and the serial port the integration opens to reach it."""

    def __init__(self) -> None:
        self.to_pd, self.to_cp = _Pipe(), _Pipe()
        self.keys: list[bytes] = []
        self.pd = osdp.PeripheralDevice(
            osdp.PDInfo(
                address=1,
                channel=_PDChannel(self.to_pd, self.to_cp),
                flags=[osdp.LibFlag.InstallMode],
            ),
            osdp.PDCapabilities([(osdp.Capability.CommunicationSecurity, 1, 0)]),
            osdp.LogLevel.Warning,
            command_handler=self._on_command,
        )

    def _on_command(self, command: osdp.Command) -> None:
        if isinstance(command, osdp.commands.Keyset):
            self.keys.append(command.data)

    def serial(self, *args, **kwargs) -> _Bus:
        for pipe in (self.to_pd, self.to_cp):
            pipe.buf.clear()
        return self

    # pyserial's Serial, as used by the integration's channel
    def read(self, n: int) -> bytes:
        return self.to_cp.take(n)

    def write(self, data: bytes) -> int:
        return self.to_pd.put(data)

    def reset_input_buffer(self) -> None:
        pass

    def close(self) -> None:
        pass


def _wait(cond: Callable[[], bool], timeout: float = BUS_TIMEOUT) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


async def _until(hass: HomeAssistant, cond: Callable[[], bool]) -> None:
    end = time.monotonic() + BUS_TIMEOUT
    while time.monotonic() < end:
        await hass.async_block_till_done()
        if cond():
            return
        await hass.async_add_executor_job(time.sleep, 0.05)
    pytest.fail("timed out")


async def _options(hass: HomeAssistant, entry: MockConfigEntry, step: str, *inputs):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": step}
    )
    for data in inputs:
        result = await hass.config_entries.options.async_configure(result["flow_id"], data)
    return result


async def test_install_then_change_key(hass: HomeAssistant) -> None:
    bus = _Bus()
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=2,
        data={CONF_PORT: "/dev/ttyOSDP", CONF_BAUDRATE: 9600},
        options={CONF_READERS: []},
    )
    entry.add_to_hass(hass)
    bus.pd.start()
    try:
        with (
            patch("custom_components.osdp.hub.serial.Serial", side_effect=bus.serial),
            patch("custom_components.osdp.hub._vendor_name", return_value="Test"),
        ):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

            # A factory-fresh reader: generate a key and install it.
            result = await _options(
                hass,
                entry,
                "add_reader",
                {"address": 1, "generate_scbk": True, "install_key": True},
            )
            assert result["type"] is FlowResultType.CREATE_ENTRY
            key = bytes.fromhex(entry.options[CONF_READERS][0][CONF_SCBK])

            # libosdp installs it over SCBK-D, then the entry reloads enforcing it.
            await _until(hass, lambda: "install_mode" not in entry.options[CONF_READERS][0])
            assert bus.keys == [key]
            hub = entry.runtime_data.hub
            assert await hass.async_add_executor_job(
                _wait, lambda: hub.cp is not None and hub.cp.is_sc_active(1)
            )
            assert hub.readers[0].flags == [osdp.LibFlag.EnforceSecure]

            # Now change it over the secure channel.
            result = await _options(
                hass,
                entry,
                "edit_reader",
                {"reader": "1"},
                {"name": "Gate", "generate_scbk": True, "install_key": True},
            )
            assert result["type"] is FlowResultType.CREATE_ENTRY
            await hass.async_block_till_done()
            new_key = bytes.fromhex(entry.options[CONF_READERS][0][CONF_SCBK])
            assert new_key != key and bus.keys == [key, new_key]

            hub = entry.runtime_data.hub
            assert await hass.async_add_executor_job(
                _wait, lambda: hub.cp is not None and hub.cp.is_sc_active(1)
            ), "the reader did not come back on the new key"
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
    finally:
        bus.pd.teardown()
