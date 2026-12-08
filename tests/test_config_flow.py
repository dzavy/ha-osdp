"""Tests for the config, reconfigure and options flows."""

from __future__ import annotations

from unittest.mock import patch

import serial

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.osdp.const import (
    CONF_ADDRESS,
    CONF_BAUDRATE,
    CONF_CARD_FORMAT,
    CONF_CONTROLLER_NAME,
    CONF_DOOR,
    CONF_NAME,
    CONF_PORT,
    CONF_READERS,
    CONF_SCBK,
    DOMAIN,
)

from .conftest import PORT


async def test_user_flow(hass: HomeAssistant, mock_osdp) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM

    with patch(
        "custom_components.osdp.config_flow.serial.Serial",
        side_effect=serial.SerialException("busy"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_PORT: "/dev/ttyBAD", CONF_BAUDRATE: 9600, CONF_CONTROLLER_NAME: "Bus"},
        )
    assert result["errors"] == {CONF_PORT: "cannot_connect"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_PORT: PORT, CONF_BAUDRATE: 9600, CONF_CONTROLLER_NAME: "Bus"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_PORT: PORT, CONF_BAUDRATE: 9600, CONF_CONTROLLER_NAME: "Bus"}
    assert result["options"] == {CONF_READERS: []}


async def test_user_flow_duplicate(hass, mock_osdp, config_entry) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_PORT: PORT, CONF_BAUDRATE: 9600, CONF_CONTROLLER_NAME: "Bus"},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reconfigure(hass, mock_osdp, config_entry) -> None:
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    result = await config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PORT: "/dev/ttyUSB7", CONF_BAUDRATE: 115200}
    )
    assert result["reason"] == "reconfigure_successful"
    assert config_entry.data[CONF_PORT] == "/dev/ttyUSB7"
    assert config_entry.data[CONF_BAUDRATE] == 115200
    assert config_entry.unique_id == f"{DOMAIN}_/dev/ttyUSB7"


async def _options_step(hass, entry, step: str):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


async def test_add_reader_applies_immediately(hass, mock_osdp, config_entry) -> None:
    """Regression: options used to be mutated in place so no reload happened."""
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert len(mock_osdp.instances) == 1

    result = await _options_step(hass, config_entry, "add_reader")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_ADDRESS: 1}
    )
    assert result["errors"] == {CONF_ADDRESS: "duplicate"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_ADDRESS: 5, CONF_SCBK: "zz"}
    )
    assert result["errors"] == {CONF_SCBK: "invalid_scbk"}

    for weak in ("00" * 16, "303132333435363738393A3B3C3D3E3F"):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_ADDRESS: 5, CONF_SCBK: weak}
        )
        assert result["errors"] == {CONF_SCBK: "weak_scbk"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_ADDRESS: 5,
            CONF_NAME: "Garage",
            CONF_SCBK: "00112233445566778899aabbccddeeff",
            CONF_DOOR: "lock.garage",
            CONF_CARD_FORMAT: "wiegand_facility_card",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    readers = config_entry.options[CONF_READERS]
    assert readers[-1] == {
        CONF_ADDRESS: 5,
        CONF_NAME: "Garage",
        CONF_SCBK: "00112233445566778899AABBCCDDEEFF",
        CONF_DOOR: "lock.garage",
        CONF_CARD_FORMAT: "wiegand_facility_card",
    }
    # The entry was reloaded with the new reader.
    assert len(mock_osdp.instances) == 2
    pd = mock_osdp.instances[-1].pd_infos[-1]
    assert pd.address == 5 and pd.scbk == bytes.fromhex("00112233445566778899aabbccddeeff")


async def test_add_reader_rejects_broadcast(hass, mock_osdp, config_entry) -> None:
    import voluptuous as vol
    import pytest

    result = await _options_step(hass, config_entry, "add_reader")
    with pytest.raises(vol.Invalid):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_ADDRESS: 127}
        )


async def test_edit_and_remove_reader(hass, mock_osdp, config_entry) -> None:
    result = await _options_step(hass, config_entry, "edit_reader")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"reader": "2"}
    )
    assert result["step_id"] == "edit_reader_details"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_NAME: "Rear door"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options[CONF_READERS][1][CONF_NAME] == "Rear door"

    result = await _options_step(hass, config_entry, "remove_reader")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_READERS: ["1"]}
    )
    assert [r[CONF_ADDRESS] for r in config_entry.options[CONF_READERS]] == [2]


async def test_edit_reader_door_and_card_format(hass, mock_osdp, config_entry) -> None:
    result = await _options_step(hass, config_entry, "edit_reader")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"reader": "1"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_NAME: "Front door", CONF_DOOR: "lock.front", CONF_CARD_FORMAT: "hex"},
    )
    reader = config_entry.options[CONF_READERS][0]
    assert reader[CONF_DOOR] == "lock.front"
    assert reader[CONF_CARD_FORMAT] == "hex"

    # Clearing the door unlinks it.
    result = await _options_step(hass, config_entry, "edit_reader")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"reader": "1"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_NAME: "Front door", CONF_CARD_FORMAT: "hex"}
    )
    assert CONF_DOOR not in config_entry.options[CONF_READERS][0]


async def test_no_settings_menu(hass, mock_osdp, config_entry) -> None:
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert "settings" not in result["menu_options"]


async def _edit(hass, entry, address: int, data: dict):
    result = await _options_step(hass, entry, "edit_reader")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"reader": str(address)}
    )
    return await hass.config_entries.options.async_configure(result["flow_id"], data)


async def test_generate_key_and_install_on_new_reader(hass, mock_osdp, config_entry) -> None:
    import osdp

    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    result = await _options_step(hass, config_entry, "add_reader")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_ADDRESS: 5, "install_key": True}
    )
    assert result["errors"] == {CONF_SCBK: "key_required"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_ADDRESS: 5, "generate_scbk": True, "install_key": True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    reader = config_entry.options[CONF_READERS][-1]
    key = reader[CONF_SCBK]
    assert len(key) == 32 and bytes.fromhex(key) not in (bytes(16), bytes(range(0x30, 0x40)))
    assert reader["install_mode"] is True
    assert "generate_scbk" not in reader and "install_key" not in reader

    cp = mock_osdp.instances[-1]
    pd = cp.pd_infos[-1]
    assert pd.scbk == bytes.fromhex(key)
    assert osdp.LibFlag.InstallMode in pd.flags
    assert osdp.LibFlag.EnforceSecure not in pd.flags

    # On SCBK-D the key isn't installed yet.
    cp.deliver(5, osdp.events.Notification(
        type=osdp.NotificationType.SecureChannelStatus, active=True, scbk_d=True
    ))
    await hass.async_block_till_done()
    assert config_entry.options[CONF_READERS][-1]["install_mode"] is True

    # The secure channel on the new key means libosdp installed it.
    cp.deliver(5, osdp.events.Notification(
        type=osdp.NotificationType.SecureChannelStatus, active=True, scbk_d=False
    ))
    await hass.async_block_till_done()
    reader = config_entry.options[CONF_READERS][-1]
    assert "install_mode" not in reader and reader[CONF_SCBK] == key
    pd = mock_osdp.instances[-1].pd_infos[-1]
    assert pd.flags == [osdp.LibFlag.EnforceSecure]


async def test_rename_keeps_pending_install(hass, mock_osdp, config_entry) -> None:
    key = "00112233445566778899AABBCCDDEEFF"
    hass.config_entries.async_update_entry(
        config_entry,
        options={CONF_READERS: [{CONF_ADDRESS: 1, CONF_NAME: "A", CONF_SCBK: key, "install_mode": True}]},
    )
    await _edit(hass, config_entry, 1, {CONF_NAME: "B", CONF_SCBK: key})
    assert config_entry.options[CONF_READERS][0]["install_mode"] is True


async def test_change_key_over_secure_channel(hass, mock_osdp, config_entry) -> None:
    import osdp
    from osdp._marshal import encode_command

    old = "00112233445566778899AABBCCDDEEFF"
    new = "FFEEDDCCBBAA99887766554433221100"
    hass.config_entries.async_update_entry(
        config_entry,
        options={CONF_READERS: [{CONF_ADDRESS: 1, CONF_NAME: "A", CONF_SCBK: old}]},
    )
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    cp = mock_osdp.instances[-1]

    # Not on the secure channel: refused, nothing stored.
    result = await _edit(hass, config_entry, 1, {CONF_NAME: "A", CONF_SCBK: new, "install_key": True})
    assert result["errors"] == {"base": "not_secure"}
    assert config_entry.options[CONF_READERS][0][CONF_SCBK] == old

    cp.set_online(1)
    cp.set_secure(1)
    await hass.async_block_till_done()

    def complete(status):
        def submit(address, command):
            cp.commands.append((address, command))
            hass.loop.call_soon_threadsafe(
                cp._internal_command_completion_handler,
                cp.pd_addr.index(address),
                encode_command(command),
                int(status),
            )
            return True
        return submit

    cp.submit_command = complete(osdp.CompletionStatus.Failed)
    result = await _edit(hass, config_entry, 1, {CONF_NAME: "A", CONF_SCBK: new, "install_key": True})
    assert result["errors"] == {"base": "keyset_failed"}
    assert config_entry.options[CONF_READERS][0][CONF_SCBK] == old

    cp.submit_command = complete(osdp.CompletionStatus.Ok)
    result = await _edit(hass, config_entry, 1, {CONF_NAME: "A", CONF_SCBK: new, "install_key": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    keyset = cp.commands[-1][1]
    assert isinstance(keyset, osdp.commands.Keyset) and keyset.data == bytes.fromhex(new)
    reader = config_entry.options[CONF_READERS][0]
    assert reader[CONF_SCBK] == new and "install_mode" not in reader
    assert mock_osdp.instances[-1].pd_infos[0].scbk == bytes.fromhex(new)
