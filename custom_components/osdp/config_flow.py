"""Config and options flows for the OSDP integration."""

from __future__ import annotations

import logging
import os
import secrets
from typing import Any

import serial
import serial.tools.list_ports
import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .card_format import CARD_FORMATS, DEFAULT_CARD_FORMAT
from .cards import normalize_card_id
from .const import (
    COMMON_BAUDRATES,
    CONF_ADDRESS,
    CONF_BAUDRATE,
    CONF_CARD_FORMAT,
    CONF_CARD_ID,
    CONF_CARD_READERS,
    CONF_CARDS,
    CONF_CONTROLLER_NAME,
    CONF_DOOR,
    CONF_INSTALL_MODE,
    CONF_NAME,
    CONF_PORT,
    CONF_READERS,
    CONF_SCBK,
    DEFAULT_BAUDRATE,
    DEFAULT_CONTROLLER_NAME,
    DOMAIN,
    DOOR_DOMAINS,
    MAX_ADDRESS,
    MIN_ADDRESS,
    SCBK_HEX_LENGTH,
)
from .hub import KeyChangeError

_LOGGER = logging.getLogger(__name__)

BY_ID_DIR = "/dev/serial/by-id"
CONF_READER = "reader"
CONF_CARD = "card"
# Form-only fields (not stored).
CONF_GENERATE_SCBK = "generate_scbk"
CONF_INSTALL_KEY = "install_key"


def _list_ports() -> list[SelectOptionDict]:
    """List serial ports, preferring stable /dev/serial/by-id paths (blocking)."""
    by_id: dict[str, str] = {}
    if os.path.isdir(BY_ID_DIR):
        for name in sorted(os.listdir(BY_ID_DIR)):
            path = os.path.join(BY_ID_DIR, name)
            by_id[os.path.realpath(path)] = path

    options: list[SelectOptionDict] = []
    for port in serial.tools.list_ports.comports():
        path = by_id.get(os.path.realpath(port.device), port.device)
        details = [port.device] if path != port.device else []
        if port.description and port.description != "n/a":
            details.append(port.description)
        label = f"{path} ({' - '.join(details)})" if details else path
        options.append(SelectOptionDict(value=path, label=label))
    return options


def _try_open(port: str, baudrate: int) -> None:
    """Open and close the port to check it is usable (blocking)."""
    serial.Serial(port, baudrate, timeout=0).close()


async def _validate_port(hass: HomeAssistant, port: str, baudrate: int) -> str | None:
    try:
        await hass.async_add_executor_job(_try_open, port, baudrate)
    except (serial.SerialException, OSError, ValueError):
        return "cannot_connect"
    return None


def _port_schema(ports: list[SelectOptionDict], defaults: dict[str, Any]) -> dict:
    port_key = (
        vol.Required(CONF_PORT, default=defaults[CONF_PORT])
        if defaults.get(CONF_PORT)
        else vol.Required(CONF_PORT)
    )
    return {
        port_key: SelectSelector(
            SelectSelectorConfig(
                options=ports, custom_value=True, mode=SelectSelectorMode.DROPDOWN
            )
        ),
        vol.Required(
            CONF_BAUDRATE, default=defaults.get(CONF_BAUDRATE, DEFAULT_BAUDRATE)
        ): vol.In(COMMON_BAUDRATES),
    }


# libosdp refuses these when the secure channel is enforced: all zeros, and
# SCBK-D, the well-known default key used only for initial key setup.
_REJECTED_SCBKS = {bytes(16), bytes(range(0x30, 0x40))}


def _scbk_error(value: str | None) -> str | None:
    """Return a form error key for an invalid SCBK, or None if it is usable."""
    if not value:
        return None
    try:
        key = bytes.fromhex(value)
    except ValueError:
        return "invalid_scbk"
    if len(value) != SCBK_HEX_LENGTH:
        return "invalid_scbk"
    if key in _REJECTED_SCBKS:
        return "weak_scbk"
    return None


def _generate_scbk() -> str:
    """A new random key, as 32 upper-case hex characters."""
    while (key := secrets.token_bytes(SCBK_HEX_LENGTH // 2)) in _REJECTED_SCBKS:
        pass
    return key.hex().upper()


def _reader_fields() -> dict:
    """Form fields shared by the add and edit reader steps."""
    return {
        vol.Optional(CONF_NAME): TextSelector(),
        vol.Optional(CONF_SCBK): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
        vol.Optional(CONF_GENERATE_SCBK, default=False): BooleanSelector(),
        vol.Optional(CONF_INSTALL_KEY, default=False): BooleanSelector(),
        vol.Optional(CONF_DOOR): EntitySelector(
            EntitySelectorConfig(domain=DOOR_DOMAINS)
        ),
        vol.Required(CONF_CARD_FORMAT, default=DEFAULT_CARD_FORMAT): SelectSelector(
            SelectSelectorConfig(
                options=CARD_FORMATS,
                translation_key=CONF_CARD_FORMAT,
                mode=SelectSelectorMode.DROPDOWN,
            )
        ),
    }


def _form_scbk(user_input: dict[str, Any]) -> tuple[str, str | None]:
    """The key a submitted form asks for (generated if requested), and any error."""
    if user_input.get(CONF_GENERATE_SCBK):
        return _generate_scbk(), None
    scbk = (user_input.get(CONF_SCBK) or "").strip().replace(" ", "").upper()
    if error := _scbk_error(scbk):
        return scbk, error
    if user_input.get(CONF_INSTALL_KEY) and not scbk:
        return scbk, "key_required"
    return scbk, None


def _redisplay(user_input: dict[str, Any], scbk: str) -> dict[str, Any]:
    """Form values to show again after an error, keeping a generated key."""
    return {**user_input, CONF_SCBK: scbk, CONF_GENERATE_SCBK: False}


def _apply_reader_fields(
    reader: dict[str, Any], user_input: dict[str, Any], scbk: str, install_mode: bool
) -> dict[str, Any]:
    """Update a reader's stored options from a submitted add/edit form."""
    address = reader[CONF_ADDRESS]
    reader[CONF_NAME] = user_input.get(CONF_NAME) or f"OSDP Reader {address}"
    reader[CONF_CARD_FORMAT] = user_input.get(CONF_CARD_FORMAT, DEFAULT_CARD_FORMAT)
    for key, value in (
        (CONF_SCBK, scbk),
        (CONF_DOOR, user_input.get(CONF_DOOR)),
        (CONF_INSTALL_MODE, bool(scbk) and install_mode),
    ):
        if value:
            reader[key] = value
        else:
            reader.pop(key, None)
    return reader


class OSDPConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for an OSDP bus."""

    VERSION = 2
    MINOR_VERSION = 2

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            port = user_input[CONF_PORT].strip()
            await self.async_set_unique_id(f"{DOMAIN}_{port}")
            self._abort_if_unique_id_configured()
            if error := await _validate_port(self.hass, port, user_input[CONF_BAUDRATE]):
                errors[CONF_PORT] = error
            else:
                return self.async_create_entry(
                    title=user_input[CONF_CONTROLLER_NAME],
                    data={
                        CONF_PORT: port,
                        CONF_BAUDRATE: user_input[CONF_BAUDRATE],
                        CONF_CONTROLLER_NAME: user_input[CONF_CONTROLLER_NAME],
                    },
                    options={CONF_READERS: []},
                )

        ports = await self.hass.async_add_executor_job(_list_ports)
        schema = vol.Schema(
            {
                **_port_schema(ports, user_input or {}),
                vol.Required(
                    CONF_CONTROLLER_NAME,
                    default=(user_input or {}).get(
                        CONF_CONTROLLER_NAME, DEFAULT_CONTROLLER_NAME
                    ),
                ): str,
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "hint": "" if ports else "No serial ports were detected; type the device path."
            },
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the serial port or baud rate of an existing bus."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            port = user_input[CONF_PORT].strip()
            existing = await self.async_set_unique_id(f"{DOMAIN}_{port}")
            if existing is not None and existing.entry_id != entry.entry_id:
                return self.async_abort(reason="already_configured")
            if error := await _validate_port_unless_ours(
                self.hass, entry, port, user_input[CONF_BAUDRATE]
            ):
                errors[CONF_PORT] = error
            else:
                # The entry's update listener reloads it when the data changes.
                self.hass.config_entries.async_update_entry(
                    entry,
                    unique_id=f"{DOMAIN}_{port}",
                    data={
                        **entry.data,
                        CONF_PORT: port,
                        CONF_BAUDRATE: user_input[CONF_BAUDRATE],
                    },
                )
                return self.async_abort(reason="reconfigure_successful")

        ports = await self.hass.async_add_executor_job(_list_ports)
        defaults = user_input or dict(entry.data)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(_port_schema(ports, defaults)),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OSDPOptionsFlowHandler:
        return OSDPOptionsFlowHandler()


async def _validate_port_unless_ours(
    hass: HomeAssistant, entry: ConfigEntry, port: str, baudrate: int
) -> str | None:
    """Our own entry holds its current port open, so don't test that one."""
    if port == entry.data.get(CONF_PORT):
        return None
    return await _validate_port(hass, port, baudrate)


class OSDPOptionsFlowHandler(OptionsFlow):
    """Manage the readers on the bus and the cards allowed on them."""

    _edit_address: int | None = None
    _edit_card: str | None = None

    @property
    def _readers(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.config_entry.options.get(CONF_READERS, [])]

    def _save(self, **changes: Any) -> ConfigFlowResult:
        return self.async_create_entry(data={**self.config_entry.options, **changes})

    def _reader_choices(self) -> list[SelectOptionDict]:
        return [
            SelectOptionDict(
                value=str(r[CONF_ADDRESS]),
                label=f"{r.get(CONF_NAME) or 'Reader'} (address {r[CONF_ADDRESS]})",
            )
            for r in sorted(self._readers, key=lambda r: r[CONF_ADDRESS])
        ]

    @property
    def _cards(self) -> list[dict[str, Any]]:
        return [dict(c) for c in self.config_entry.options.get(CONF_CARDS, [])]

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        menu = ["add_card"]
        if self._cards:
            menu += ["edit_card", "remove_card"]
        menu.append("add_reader")
        if self._readers:
            menu += ["edit_reader", "remove_reader"]
        return self.async_show_menu(step_id="init", menu_options=menu)

    # --------------------------------------------------------------------- cards

    def _card_choices(self) -> list[SelectOptionDict]:
        return [
            SelectOptionDict(
                value=c[CONF_CARD_ID],
                label=f"{c.get(CONF_NAME) or c[CONF_CARD_ID]} ({c[CONF_CARD_ID]})",
            )
            for c in sorted(
                self._cards, key=lambda c: (c.get(CONF_NAME) or "").casefold()
            )
        ]

    def _recent_card_choices(self) -> list[SelectOptionDict]:
        """Unknown cards presented to a reader recently, to pick from."""
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return []
        return [
            SelectOptionDict(
                value=recent.card_id,
                label=f"{recent.card_id} ({recent.reader}, "
                f"{dt_util.as_local(recent.seen).strftime('%H:%M')})",
            )
            for recent in self.config_entry.runtime_data.hub.cards.recent
        ]

    def _card_schema(self, recent: list[SelectOptionDict] | None) -> vol.Schema:
        """Add form (offering recently presented cards) or edit form (recent None)."""
        card_id_selector = (
            TextSelector()
            if recent is None
            else SelectSelector(
                SelectSelectorConfig(
                    options=recent, custom_value=True, mode=SelectSelectorMode.DROPDOWN
                )
            )
        )
        fields: dict[Any, Any] = {
            vol.Required(CONF_CARD_ID): card_id_selector,
            vol.Required(CONF_NAME): TextSelector(),
        }
        if self._readers:
            fields[vol.Optional(CONF_CARD_READERS)] = SelectSelector(
                SelectSelectorConfig(options=self._reader_choices(), multiple=True)
            )
        return vol.Schema(fields)

    def _card_from_form(
        self, user_input: dict[str, Any], replacing: str | None = None
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """A card's stored options from a submitted add/edit form, and any errors."""
        card_id = normalize_card_id(user_input.get(CONF_CARD_ID) or "")
        name = (user_input.get(CONF_NAME) or "").strip()
        card: dict[str, Any] = {CONF_CARD_ID: card_id, CONF_NAME: name or card_id}
        if readers := sorted(int(a) for a in user_input.get(CONF_CARD_READERS) or ()):
            card[CONF_CARD_READERS] = readers
        if not card_id:
            return card, {CONF_CARD_ID: "card_id_required"}
        if card_id != replacing and any(
            c[CONF_CARD_ID] == card_id for c in self._cards
        ):
            return card, {CONF_CARD_ID: "card_exists"}
        return card, {}

    async def async_step_add_card(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            card, errors = self._card_from_form(user_input)
            if not errors:
                return self._save(cards=[*self._cards, card])

        return self.async_show_form(
            step_id="add_card",
            data_schema=self.add_suggested_values_to_schema(
                self._card_schema(self._recent_card_choices()), user_input or {}
            ),
            errors=errors,
        )

    async def async_step_edit_card(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._edit_card = user_input[CONF_CARD]
            return await self.async_step_edit_card_details()
        return self.async_show_form(
            step_id="edit_card",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_CARD): SelectSelector(
                        SelectSelectorConfig(options=self._card_choices())
                    )
                }
            ),
        )

    async def async_step_edit_card_details(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        cards = self._cards
        index = next(i for i, c in enumerate(cards) if c[CONF_CARD_ID] == self._edit_card)
        errors: dict[str, str] = {}
        if user_input is not None:
            card, errors = self._card_from_form(user_input, replacing=self._edit_card)
            if not errors:
                cards[index] = card
                return self._save(cards=cards)

        current = cards[index]
        return self.async_show_form(
            step_id="edit_card_details",
            data_schema=self.add_suggested_values_to_schema(
                self._card_schema(None),
                user_input
                or {
                    **current,
                    CONF_CARD_READERS: [
                        str(a) for a in current.get(CONF_CARD_READERS, [])
                    ],
                },
            ),
            errors=errors,
            description_placeholders={
                "name": current.get(CONF_NAME) or current[CONF_CARD_ID]
            },
        )

    async def async_step_remove_card(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            remove = set(user_input[CONF_CARDS])
            return self._save(
                cards=[c for c in self._cards if c[CONF_CARD_ID] not in remove]
            )
        return self.async_show_form(
            step_id="remove_card",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_CARDS): SelectSelector(
                        SelectSelectorConfig(options=self._card_choices(), multiple=True)
                    )
                }
            ),
        )

    # ------------------------------------------------------------------- readers

    async def async_step_add_reader(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        readers = self._readers
        errors: dict[str, str] = {}
        if user_input is not None:
            address = int(user_input[CONF_ADDRESS])
            scbk, scbk_error = _form_scbk(user_input)
            if any(r[CONF_ADDRESS] == address for r in readers):
                errors[CONF_ADDRESS] = "duplicate"
            elif scbk_error:
                errors[CONF_SCBK] = scbk_error
            else:
                # A new reader gets its key over SCBK-D, in install mode.
                reader = _apply_reader_fields(
                    {CONF_ADDRESS: address},
                    user_input,
                    scbk,
                    install_mode=user_input.get(CONF_INSTALL_KEY, False),
                )
                return self._save(readers=[*readers, reader])
            user_input = _redisplay(user_input, scbk)

        used = {r[CONF_ADDRESS] for r in readers}
        next_free = next(
            (a for a in range(MIN_ADDRESS + 1, MAX_ADDRESS + 1) if a not in used),
            MIN_ADDRESS,
        )
        schema = vol.Schema(
            {
                vol.Required(CONF_ADDRESS, default=next_free): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_ADDRESS,
                        max=MAX_ADDRESS,
                        step=1,
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                **_reader_fields(),
            }
        )
        return self.async_show_form(
            step_id="add_reader",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
        )

    async def async_step_edit_reader(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._edit_address = int(user_input[CONF_READER])
            return await self.async_step_edit_reader_details()
        return self.async_show_form(
            step_id="edit_reader",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_READER): SelectSelector(
                        SelectSelectorConfig(options=self._reader_choices())
                    )
                }
            ),
        )

    async def async_step_edit_reader_details(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        readers = self._readers
        current = next(r for r in readers if r[CONF_ADDRESS] == self._edit_address)
        errors: dict[str, str] = {}
        if user_input is not None:
            scbk, scbk_error = _form_scbk(user_input)
            old_scbk = current.get(CONF_SCBK)
            pending = bool(old_scbk and current.get(CONF_INSTALL_MODE))
            install_mode = False
            if scbk_error:
                errors[CONF_SCBK] = scbk_error
            elif not user_input.get(CONF_INSTALL_KEY):
                # Only the stored key changes; keep a pending install going.
                install_mode = pending and scbk == old_scbk
            elif old_scbk and not pending:
                # The reader has a key: change it over the secure channel.
                if scbk != old_scbk:
                    errors.update(await self._change_key(scbk))
            else:
                install_mode = True
            if not errors:
                _apply_reader_fields(current, user_input, scbk, install_mode)
                return self._save(readers=readers)
            user_input = _redisplay(user_input, scbk)

        schema = vol.Schema(_reader_fields())
        return self.async_show_form(
            step_id="edit_reader_details",
            data_schema=self.add_suggested_values_to_schema(
                schema, user_input or current
            ),
            errors=errors,
            description_placeholders={"address": str(self._edit_address)},
        )

    async def _change_key(self, scbk: str) -> dict[str, str]:
        """Install a new key on the reader being edited; return form errors."""
        assert self._edit_address is not None
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return {"base": "not_secure"}
        hub = self.config_entry.runtime_data.hub
        try:
            await hub.async_change_key(self._edit_address, bytes.fromhex(scbk))
        except KeyChangeError as exc:
            _LOGGER.warning(
                "Changing the key of reader %s failed: %s", self._edit_address, exc
            )
            if not hub.cp or not hub.cp.is_sc_active(self._edit_address):
                return {"base": "not_secure"}
            return {"base": "keyset_failed"}
        return {}

    async def async_step_remove_reader(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            remove = {int(a) for a in user_input[CONF_READERS]}
            return self._save(
                readers=[r for r in self._readers if r[CONF_ADDRESS] not in remove]
            )
        return self.async_show_form(
            step_id="remove_reader",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_READERS): SelectSelector(
                        SelectSelectorConfig(
                            options=self._reader_choices(), multiple=True
                        )
                    )
                }
            ),
        )
