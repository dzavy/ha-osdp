"""Tests for the card list: options flow, access decisions and device triggers."""

from __future__ import annotations

import struct

import osdp

from homeassistant.components import automation
from homeassistant.components.device_automation import DeviceAutomationType
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_get_device_automations,
)

from custom_components.osdp.cards import CardList, normalize_card_id
from custom_components.osdp.const import (
    CONF_CARD_ID,
    CONF_CARD_READERS,
    CONF_CARDS,
    CONF_NAME,
    DOMAIN,
    EVENT_OSDP,
    reader_identifier,
)


async def _setup(hass: HomeAssistant, entry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _scan(cp, address: int, number: int) -> None:
    cp.deliver(
        address,
        osdp.events.CardRead(
            format=osdp.CardFormat.Wiegand, data=struct.pack(">L", number)
        ),
    )


async def _menu(hass, entry, step: str):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    assert step in result["menu_options"]
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


def test_card_list() -> None:
    cards = CardList(
        [
            {CONF_CARD_ID: "04 a1 b2 c3", CONF_NAME: "Alice"},
            {CONF_CARD_ID: "123", CONF_NAME: "Bob", CONF_CARD_READERS: [2]},
        ]
    )
    assert normalize_card_id(" 04 a1b2c3 ") == "04A1B2C3"
    assert cards.check("04A1B2C3", 1, "Front").name == "Alice"
    assert cards.check("123", 2, "Back").name == "Bob"
    # Known, but not on this reader: denied, and not offered as a new card.
    assert cards.check("123", 1, "Front") is None
    assert cards.recent == []

    for n in range(12):
        assert cards.check(str(1000 + n), 1, "Front") is None
    cards.check("1003", 2, "Back")
    recent = cards.recent
    assert len(recent) == 10
    assert recent[0].card_id == "1003" and recent[0].reader == "Back"
    assert "1000" not in {r.card_id for r in recent}

    # Adding a card takes it off the recent list.
    cards.update([{CONF_CARD_ID: "1003", CONF_NAME: "Carol"}])
    assert "1003" not in {r.card_id for r in cards.recent}
    assert cards.check("04A1B2C3", 1, "Front") is None


async def test_add_scanned_card_without_reload(hass, mock_osdp, config_entry) -> None:
    await _setup(hass, config_entry)
    cp = mock_osdp.instances[0]
    events = async_capture_events(hass, EVENT_OSDP)

    _scan(cp, 1, 77705923)
    await hass.async_block_till_done()
    assert events[-1].data["access"] == "denied"
    assert events[-1].data["card_name"] is None
    state = hass.states.get("event.front_door_card")
    assert state.attributes["access"] == "denied"

    # The card just presented is offered in the add form.
    result = await _menu(hass, config_entry, "add_card")
    options = result["data_schema"].schema[CONF_CARD_ID].config["options"]
    assert options[0]["value"] == "77705923"
    assert "Front door" in options[0]["label"]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_CARD_ID: "", CONF_NAME: "Alice"}
    )
    assert result["errors"] == {CONF_CARD_ID: "card_id_required"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_CARD_ID: "77705923", CONF_NAME: "Alice"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert config_entry.options[CONF_CARDS] == [
        {CONF_CARD_ID: "77705923", CONF_NAME: "Alice"}
    ]
    # Applied in place: the bus was not restarted.
    assert len(mock_osdp.instances) == 1
    assert config_entry.state is ConfigEntryState.LOADED

    _scan(cp, 1, 77705923)
    await hass.async_block_till_done()
    assert events[-1].data["access"] == "granted"
    assert events[-1].data["card_name"] == "Alice"
    state = hass.states.get("event.front_door_card")
    assert state.attributes["access"] == "granted"
    assert state.attributes["card_name"] == "Alice"

    # Adding it again is refused.
    result = await _menu(hass, config_entry, "add_card")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_CARD_ID: "77705923", CONF_NAME: "Again"}
    )
    assert result["errors"] == {CONF_CARD_ID: "card_exists"}


async def test_edit_and_remove_card(hass, mock_osdp, config_entry) -> None:
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            **config_entry.options,
            CONF_CARDS: [
                {CONF_CARD_ID: "111", CONF_NAME: "Alice"},
                {CONF_CARD_ID: "222", CONF_NAME: "Bob"},
            ],
        },
    )
    await _setup(hass, config_entry)
    cp = mock_osdp.instances[0]
    events = async_capture_events(hass, EVENT_OSDP)

    # Limit Bob's card to the back door.
    result = await _menu(hass, config_entry, "edit_card")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"card": "222"}
    )
    assert result["step_id"] == "edit_card_details"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_CARD_ID: "111", CONF_NAME: "Bob", CONF_CARD_READERS: ["2"]},
    )
    assert result["errors"] == {CONF_CARD_ID: "card_exists"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_CARD_ID: "222", CONF_NAME: "Bob", CONF_CARD_READERS: ["2"]},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert config_entry.options[CONF_CARDS][1] == {
        CONF_CARD_ID: "222",
        CONF_NAME: "Bob",
        CONF_CARD_READERS: [2],
    }

    _scan(cp, 1, 222)
    _scan(cp, 2, 222)
    await hass.async_block_till_done()
    assert [e.data["access"] for e in events] == ["denied", "granted"]

    result = await _menu(hass, config_entry, "remove_card")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_CARDS: ["111"]}
    )
    await hass.async_block_till_done()
    assert [c[CONF_CARD_ID] for c in config_entry.options[CONF_CARDS]] == ["222"]
    _scan(cp, 1, 111)
    await hass.async_block_till_done()
    assert events[-1].data["access"] == "denied"
    assert len(mock_osdp.instances) == 1


async def test_reader_change_still_reloads(hass, mock_osdp, config_entry) -> None:
    await _setup(hass, config_entry)
    result = await _menu(hass, config_entry, "remove_reader")
    await hass.config_entries.options.async_configure(
        result["flow_id"], {"readers": ["2"]}
    )
    await hass.async_block_till_done()
    assert len(mock_osdp.instances) == 2


async def test_access_device_triggers(hass, mock_osdp, config_entry) -> None:
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            **config_entry.options,
            CONF_CARDS: [{CONF_CARD_ID: "111", CONF_NAME: "Alice"}],
        },
    )
    await _setup(hass, config_entry)
    device = dr.async_get(hass).async_get_device_by_identifier(
        reader_identifier(config_entry.entry_id, 1), config_entry.entry_id
    )
    triggers = await async_get_device_automations(
        hass, DeviceAutomationType.TRIGGER, device.id
    )
    types = {t["type"] for t in triggers if t["domain"] == DOMAIN}
    assert types == {"access_granted", "access_denied", "tag_scanned", "keypress"}

    calls: list[str] = []
    hass.services.async_register("test", "record", lambda call: calls.append(call.data["what"]))
    assert await async_setup_component(
        hass,
        automation.DOMAIN,
        {
            automation.DOMAIN: [
                {
                    "triggers": {
                        "platform": "device",
                        "domain": DOMAIN,
                        "device_id": device.id,
                        "type": trigger_type,
                    },
                    "actions": {
                        "action": "test.record",
                        "data": {"what": trigger_type},
                    },
                }
                for trigger_type in ("access_granted", "access_denied", "tag_scanned")
            ]
        },
    )
    cp = mock_osdp.instances[0]
    _scan(cp, 1, 111)
    await hass.async_block_till_done()
    assert sorted(calls) == ["access_granted", "tag_scanned"]
    calls.clear()
    _scan(cp, 1, 999)
    await hass.async_block_till_done()
    assert sorted(calls) == ["access_denied", "tag_scanned"]
