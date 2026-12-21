"""Fixtures for OSDP tests."""

from __future__ import annotations

from collections.abc import Generator
from unittest.mock import patch

import osdp
from osdp._marshal import encode_command, encode_event
import pytest

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.osdp.const import (
    CONF_ADDRESS,
    CONF_BAUDRATE,
    CONF_CONTROLLER_NAME,
    CONF_NAME,
    CONF_PORT,
    CONF_READERS,
    DOMAIN,
)

PORT = "/dev/serial/by-id/usb-test-if00"


@pytest.fixture(autouse=True, scope="session")
def mock_bluetooth_adapters() -> Generator[None]:
    """Override the HA plugin's bluetooth hardware mock.

    This integration never touches bluetooth, and the plugin's version patches
    habluetooth internals that move between releases (habluetooth 10 removed
    ``habluetooth.util.recover_adapter``), which breaks every test at setup.
    """
    yield


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Enable custom integrations in all tests."""
    return


class FakeControlPanel(osdp.ControlPanel):
    """A real libosdp ControlPanel whose bus thread is not started.

    The C context is created from the integration's PDInfos, commands go
    through libosdp's own encoder, and events/notifications are fed through its
    real event path (``deliver``), so the tests exercise the 4.x API itself.
    """

    instances: list[FakeControlPanel] = []

    def __init__(self, pd_infos, log_level=osdp.LogLevel.Info, event_handler=None):
        super().__init__(pd_infos, log_level, event_handler)
        self.pd_infos = pd_infos
        self.started = False
        self.commands: list[tuple[int, osdp.Command]] = []
        FakeControlPanel.instances.append(self)

    def start(self):
        self.started = True

    def stop(self):
        self.started = False

    def submit_command(self, address, command):
        encode_command(command)  # raises if libosdp can't encode it
        self.commands.append((address, command))
        return True

    # -- test helpers: feed events the way libosdp's C layer does --------------

    def deliver(self, address: int, event: osdp.Event) -> None:
        self._internal_event_handler(self.pd_addr.index(address), encode_event(event))

    def set_online(self, address: int, online: bool = True) -> None:
        self.deliver(
            address,
            osdp.events.Notification(
                type=osdp.NotificationType.PeripheralDeviceStatus, online=online
            ),
        )

    def set_secure(self, address: int, active: bool = True) -> None:
        self.deliver(
            address,
            osdp.events.Notification(
                type=osdp.NotificationType.SecureChannelStatus, active=active
            ),
        )

    def report_identity(self, address: int, **ident: int) -> None:
        self.deliver(
            address,
            osdp.events.Notification(type=osdp.NotificationType.PdId, **ident),
        )


@pytest.fixture
def mock_osdp() -> Generator[type[FakeControlPanel]]:
    """Patch libosdp and pyserial."""
    FakeControlPanel.instances = []
    with (
        patch("custom_components.osdp.hub.osdp.ControlPanel", FakeControlPanel),
        patch("custom_components.osdp.hub.serial.Serial") as mock_serial,
        patch("custom_components.osdp.config_flow.serial.Serial"),
        patch("custom_components.osdp.config_flow._list_ports", return_value=[]),
        patch("custom_components.osdp.hub._vendor_name", return_value="Test Vendor"),
    ):
        mock_serial.return_value.read.return_value = b""
        yield FakeControlPanel


@pytest.fixture
def config_entry(hass: HomeAssistant) -> MockConfigEntry:
    """A v2 config entry with readers at addresses 1 and 2."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=f"{DOMAIN}_{PORT}",
        title="Front door bus",
        data={CONF_PORT: PORT, CONF_BAUDRATE: 9600, CONF_CONTROLLER_NAME: "Front door bus"},
        options={
            CONF_READERS: [
                {CONF_ADDRESS: 1, CONF_NAME: "Front door"},
                {CONF_ADDRESS: 2, CONF_NAME: "Back door"},
            ]
        },
    )
    entry.add_to_hass(hass)
    return entry
