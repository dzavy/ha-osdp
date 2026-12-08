"""OSDP bus handling: serial channel, ControlPanel lifecycle and polling."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from functools import lru_cache
import logging
import threading
from typing import Any

import osdp
import serial

from homeassistant.components import tag
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .card_format import DEFAULT_CARD_FORMAT, format_card
from .cards import CardList
from .const import (
    ACCESS_DENIED,
    ACCESS_GRANTED,
    CONF_ADDRESS,
    CONF_BAUDRATE,
    CONF_CARD_FORMAT,
    CONF_CARDS,
    CONF_DOOR,
    CONF_INSTALL_MODE,
    CONF_NAME,
    CONF_PORT,
    CONF_READERS,
    CONF_SCBK,
    DEFAULT_BAUDRATE,
    EVENT_OSDP,
    EVENT_TYPE_KEYPRESS,
    EVENT_TYPE_TAG_SCANNED,
    KEYSET_TIMEOUT,
    reader_identifier,
    signal_reader_event,
)

_LOGGER = logging.getLogger(__name__)
# libosdp's own messages are routed here (see ``setup_libosdp_logging``), so
# they can be tuned with ``logger: logs: osdp: debug``.
_LIB_LOGGER = logging.getLogger("osdp")

# OSDP keypad encoding: '*' is sent as 0x7F and '#' as 0x0D.
_KEYPAD_MAP = {0x7F: "*", 0x0D: "#"}

_LIB_TO_PY_LEVEL = {
    osdp.LogLevel.Emergency: logging.CRITICAL,
    osdp.LogLevel.Alert: logging.CRITICAL,
    osdp.LogLevel.Critical: logging.CRITICAL,
    osdp.LogLevel.Error: logging.ERROR,
    osdp.LogLevel.Warning: logging.WARNING,
    osdp.LogLevel.Notice: logging.INFO,
    osdp.LogLevel.Info: logging.INFO,
    osdp.LogLevel.Debug: logging.DEBUG,
}


def _libosdp_log_handler(
    pd_address: int, level: osdp.LogLevel, message: str, file: str, line: int
) -> None:
    """Forward a libosdp log message to Python logging (runs on libosdp's thread)."""
    if pd_address >= 0:
        message = f"PD {pd_address}: {message}"
    _LIB_LOGGER.log(_LIB_TO_PY_LEVEL.get(level, logging.WARNING), "%s", message)


def setup_libosdp_logging() -> None:
    """Send libosdp's log output (process wide) to Home Assistant's log."""
    osdp.set_log_handler(_libosdp_log_handler)


def _libosdp_log_level() -> osdp.LogLevel:
    """libosdp filters messages itself; only ask for what the ``osdp`` logger shows."""
    level = _LIB_LOGGER.getEffectiveLevel()
    if level <= logging.DEBUG:
        return osdp.LogLevel.Debug
    if level <= logging.INFO:
        return osdp.LogLevel.Info
    if level <= logging.WARNING:
        return osdp.LogLevel.Warning
    return osdp.LogLevel.Error


class OSDPSetupError(Exception):
    """libosdp refused the reader configuration."""


class KeyChangeError(HomeAssistantError):
    """A new secure channel key could not be installed on a reader."""


@dataclass(frozen=True)
class ReaderConfig:
    """Configuration of one reader (peripheral device) on the bus."""

    address: int
    name: str
    scbk: str | None = None
    door: str | None = None
    card_format: str = DEFAULT_CARD_FORMAT
    install_mode: bool = False

    @property
    def flags(self) -> list[osdp.LibFlag]:
        """libosdp flags for this reader."""
        if not self.scbk:
            return []
        if self.install_mode:
            # libosdp tries the key, falls back to SCBK-D and then installs the
            # key with osdp_KEYSET. Notifications tell us when that is done.
            return [osdp.LibFlag.InstallMode, osdp.LibFlag.EnableNotification]
        return [osdp.LibFlag.EnforceSecure]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReaderConfig:
        """Build from the options dict representation."""
        return cls(
            address=int(data[CONF_ADDRESS]),
            name=data.get(CONF_NAME) or f"OSDP Reader {data[CONF_ADDRESS]}",
            scbk=data.get(CONF_SCBK) or None,
            door=data.get(CONF_DOOR) or None,
            card_format=data.get(CONF_CARD_FORMAT) or DEFAULT_CARD_FORMAT,
            install_mode=bool(data.get(CONF_SCBK) and data.get(CONF_INSTALL_MODE)),
        )


@dataclass(frozen=True)
class ReaderIdentity:
    """Identity reported by a reader (osdp_PDID reply), formatted for display."""

    manufacturer: str
    model: str
    hw_version: str
    serial_number: str
    sw_version: str


@dataclass
class BusState:
    """Snapshot of the bus, produced by every coordinator poll."""

    connected: bool
    online: set[int] = field(default_factory=set)
    secure: set[int] = field(default_factory=set)
    identities: dict[int, ReaderIdentity] = field(default_factory=dict)


@lru_cache(maxsize=64)
def _vendor_name(vendor_code: int) -> str:
    """Resolve an IEEE OUI vendor code to a name (blocking, cached)."""
    tmphex = f"{vendor_code:0>6X}"
    oui = f"{tmphex[4:6]}:{tmphex[2:4]}:{tmphex[0:2]}"
    try:
        from ouilookup import OuiLookup  # noqa: PLC0415  (heavy import, lazy)

        result = OuiLookup().query(oui)
        name = next(iter(result[0].values()))
        if name:
            return str(name)
    except Exception:  # noqa: BLE001 - lookup is best effort
        _LOGGER.debug("OUI lookup failed for %s", oui, exc_info=True)
    return oui


def _has_identity(pd_id: osdp.PdId) -> bool:
    """libosdp reports all-zero identity until the reader has sent its PDID."""
    return any(
        (
            pd_id.version,
            pd_id.model,
            pd_id.vendor_code,
            pd_id.serial_number,
            pd_id.firmware_version,
        )
    )


def _format_identity(pd_id: osdp.PdId) -> ReaderIdentity:
    """Turn a libosdp PdId into display strings (blocking: may do OUI lookup)."""
    serial_number = pd_id.serial_number
    if serial_number < 0:
        serial_number += 2**32
    serial_hex = f"{serial_number:0>8X}"
    fw_hex = f"{pd_id.firmware_version:0>6X}"
    return ReaderIdentity(
        manufacturer=_vendor_name(pd_id.vendor_code),
        model=f"{pd_id.model:0>2X}",
        hw_version=f"{pd_id.version:0>2X}",
        serial_number=f"{serial_hex[6:8]}{serial_hex[4:6]}{serial_hex[2:4]}{serial_hex[0:2]}",
        sw_version=f"{fw_hex[0:2]}.{fw_hex[2:4]}.{fw_hex[4:6]}",
    )


class ReconnectingSerialChannel(osdp.Channel):
    """osdp.Channel over pyserial that survives the adapter being unplugged.

    Unlike ``osdp.SerialChannel``, an I/O error doesn't propagate into libosdp's
    refresh thread: the port is closed, reads return nothing and writes return 0
    (libosdp then offers the packet again), and the coordinator calls ``reopen``
    periodically from the executor.
    """

    def __init__(self, device: str, speed: int) -> None:
        self._device = device
        self._speed = speed
        self._lock = threading.Lock()
        self._dev: serial.Serial | None = None
        self.last_error: str | None = None

    @property
    def is_open(self) -> bool:
        return self._dev is not None

    def open(self) -> None:
        """Open the port, raising on failure (blocking)."""
        with self._lock:
            if self._dev is None:
                self._dev = serial.Serial(self._device, self._speed, timeout=0)
                self.last_error = None

    def reopen(self) -> bool:
        """Try to reopen a closed port; return True if open afterwards."""
        try:
            self.open()
        except (serial.SerialException, OSError) as exc:
            self.last_error = str(exc)
            return False
        _LOGGER.info("Serial port %s reopened", self._device)
        return True

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        if self._dev is not None:
            try:
                self._dev.close()
            except Exception:  # noqa: BLE001
                pass
            self._dev = None

    def _fail(self, exc: Exception) -> None:
        if self._dev is not None:
            _LOGGER.warning("Serial port %s failed: %s", self._device, exc)
        self.last_error = str(exc)
        self._close_locked()

    def read(self, max_read: int) -> bytes:
        with self._lock:
            if self._dev is None:
                return b""
            try:
                return bytes(self._dev.read(max_read))
            except (serial.SerialException, OSError) as exc:
                self._fail(exc)
                return b""

    def write(self, data: bytes) -> int:
        """Write all of ``data`` and return its length, or 0 to have it retried."""
        with self._lock:
            if self._dev is None:
                return 0
            try:
                written = self._dev.write(data) or 0
            except (serial.SerialException, OSError) as exc:
                self._fail(exc)
                return 0
            # libosdp treats writes as all or nothing: a partial write would
            # drop the packet, so report it as not taken and let it retry.
            return written if written == len(data) else 0

    def flush(self) -> None:
        """Discard unread input (libosdp resynchronising on the bus)."""
        with self._lock:
            if self._dev is None:
                return
            try:
                self._dev.reset_input_buffer()
            except (serial.SerialException, OSError) as exc:
                self._fail(exc)


def _bus_settings(entry: ConfigEntry) -> tuple[dict[str, Any], dict[str, Any]]:
    """The entry's settings other than the card list, which applies without a restart."""
    options = {k: v for k, v in entry.options.items() if k != CONF_CARDS}
    return dict(entry.data), options


class OSDPHub:
    """One OSDP bus (serial port) with its ControlPanel and readers."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.port: str = entry.data[CONF_PORT]
        self.baudrate: int = int(entry.data.get(CONF_BAUDRATE, DEFAULT_BAUDRATE))
        self.readers: list[ReaderConfig] = [
            ReaderConfig.from_dict(r) for r in entry.options.get(CONF_READERS, [])
        ]
        self._readers_by_address = {r.address: r for r in self.readers}
        self.cards = CardList(entry.options.get(CONF_CARDS, []))
        # What the bus was started with, to tell whether a change needs a restart.
        self._started_with = _bus_settings(entry)
        self.channel = ReconnectingSerialChannel(self.port, self.baudrate)
        self.cp: osdp.ControlPanel | None = None
        # Identity is static; cache it once read so we don't redo the lookup.
        self._identities: dict[int, ReaderIdentity] = {}
        # Key changes waiting for the reader to acknowledge osdp_KEYSET.
        self._keyset_waiters: dict[int, asyncio.Future[osdp.CompletionStatus]] = {}
        self._key_installed: set[int] = set()

    @property
    def addresses(self) -> list[int]:
        return [r.address for r in self.readers]

    def only_cards_changed(self, entry: ConfigEntry) -> bool:
        """Whether the entry differs from what the bus runs with only in its cards."""
        return _bus_settings(entry) == self._started_with

    # ----------------------------------------------------------------- lifecycle

    def start(self) -> None:
        """Open the port and start the ControlPanel (blocking).

        Raises serial.SerialException / OSError if the port can't be opened and
        OSDPSetupError if libosdp rejects the reader configuration.
        """
        self.channel.open()
        if not self.readers:
            return
        pd_infos = [
            osdp.PDInfo(
                address=r.address,
                channel=self.channel,
                scbk=bytes.fromhex(r.scbk) if r.scbk else None,
                name=r.name,
                flags=r.flags,
                baud_rate=self.baudrate,
            )
            for r in self.readers
        ]
        try:
            self.cp = osdp.ControlPanel(
                pd_infos, _libosdp_log_level(), self._event_handler
            )
        except Exception as exc:  # libosdp raises a bare Exception
            raise OSDPSetupError(str(exc)) from exc
        self.cp.set_command_completion_handler(self._command_completion_handler)
        self.cp.start()

    def stop(self) -> None:
        """Stop the ControlPanel thread and close the port (blocking)."""
        if self.cp is not None:
            try:
                self.cp.teardown()
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning("Error stopping OSDP ControlPanel: %s", exc)
            self.cp = None
        self.channel.close()

    # -------------------------------------------------------------------- events

    def _event_handler(self, address: int, event: osdp.Event) -> int:
        """Called by libosdp on its own thread; hand off to the event loop.

        Any exception here would surface inside libosdp, so none may escape.
        """
        try:
            # libosdp also queues every event for its polling get_event() API,
            # which we don't use; drain it so the queue doesn't grow forever.
            if self.cp is not None:
                self.cp.get_event(address, timeout=-1)
            self.hass.loop.call_soon_threadsafe(
                self._async_handle_event, address, event
            )
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Failed to dispatch OSDP event %s", event)
        return 0

    def _command_completion_handler(
        self, address: int, command: osdp.Command, status: osdp.CompletionStatus
    ) -> None:
        """Called by libosdp on its own thread when a submitted command settles."""
        if isinstance(command, osdp.commands.Keyset):
            self.hass.loop.call_soon_threadsafe(
                self._async_keyset_done, address, status
            )

    @callback
    def _async_keyset_done(self, address: int, status: osdp.CompletionStatus) -> None:
        if (waiter := self._keyset_waiters.pop(address, None)) and not waiter.done():
            waiter.set_result(status)

    @callback
    def _async_handle_notification(
        self, address: int, note: osdp.events.Notification
    ) -> None:
        """Finish provisioning once a reader runs the secure channel on its new key."""
        reader = self._readers_by_address.get(address)
        if (
            reader is None
            or not reader.install_mode
            or note.type is not osdp.NotificationType.SecureChannelStatus
            or not note.active
            or note.scbk_d
            or address in self._key_installed
        ):
            return
        self._key_installed.add(address)
        _LOGGER.info("Secure channel key installed on reader %s", address)
        readers = [
            {k: v for k, v in r.items() if k != CONF_INSTALL_MODE}
            if int(r[CONF_ADDRESS]) == address
            else r
            for r in self.entry.options.get(CONF_READERS, [])
        ]
        # Reloads the entry, which now enforces the secure channel.
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, CONF_READERS: readers}
        )

    async def async_change_key(self, address: int, scbk: bytes) -> None:
        """Install a new key on a reader over its current secure channel.

        On success libosdp already uses the new key; the caller must store it.
        """
        cp = self.cp
        if cp is None or address not in self._readers_by_address:
            raise KeyChangeError("The reader is not running")
        if not cp.is_sc_active(address):
            raise KeyChangeError("The reader is not online over the secure channel")
        if address in self._keyset_waiters:
            raise KeyChangeError("A key change is already in progress")
        waiter = self.hass.loop.create_future()
        self._keyset_waiters[address] = waiter
        try:
            queued = await self.hass.async_add_executor_job(
                self.submit_command, address, osdp.commands.Keyset(data=scbk)
            )
            if not queued:
                raise KeyChangeError("The key change could not be queued")
            async with asyncio.timeout(KEYSET_TIMEOUT):
                status = await waiter
        except TimeoutError as exc:
            raise KeyChangeError("The reader did not answer") from exc
        finally:
            self._keyset_waiters.pop(address, None)
        if status is not osdp.CompletionStatus.Ok:
            raise KeyChangeError(f"The reader did not accept the key ({status.name})")

    @callback
    def _async_handle_event(self, address: int, event: osdp.Event) -> None:
        """Process a PD event on the event loop."""
        _LOGGER.debug("Reader %s event: %s", address, event)
        if isinstance(event, osdp.events.Notification):
            self._async_handle_notification(address, event)
            return
        devreg = dr.async_get(self.hass)
        device = devreg.async_get_device_by_identifier(
            reader_identifier(self.entry.entry_id, address), self.entry.entry_id
        )
        reader = self._readers_by_address.get(address)
        if device is None or reader is None:
            return

        if isinstance(event, osdp.events.CardRead):
            tag_id = format_card(event, reader.card_format)
            card = self.cards.check(tag_id, address, reader.name)
            _LOGGER.debug(
                "Card %s on reader %s: access %s",
                tag_id,
                address,
                f"granted ({card.name})" if card else "denied",
            )
            payload = {
                "type": EVENT_TYPE_TAG_SCANNED,
                "tag_id": tag_id,
                "access": ACCESS_GRANTED if card else ACCESS_DENIED,
                "card_name": card.name if card else None,
                "device_id": device.id,
                "address": address,
                "reader_no": event.reader_no,
                "door": reader.door,
            }
            self.hass.async_create_task(
                tag.async_scan_tag(self.hass, tag_id, device.id),
                eager_start=True,
            )
        elif isinstance(event, osdp.events.KeyPress):
            keys = "".join(_KEYPAD_MAP.get(b, chr(b)) for b in event.data)
            payload = {
                "type": EVENT_TYPE_KEYPRESS,
                "keys": keys,
                "device_id": device.id,
                "address": address,
                "reader_no": event.reader_no,
                "door": reader.door,
            }
        else:
            return

        self.hass.bus.async_fire(EVENT_OSDP, payload)
        async_dispatcher_send(
            self.hass, signal_reader_event(self.entry.entry_id, address), payload
        )

    # ------------------------------------------------------------------- polling

    def poll(self) -> BusState:
        """Collect bus state (blocking: may reopen the serial port).

        libosdp tracks online / secure-channel state and reader identity from its
        own notifications, so reading them is cheap and takes no lock.
        """
        if not self.channel.is_open and not self.channel.reopen():
            return BusState(connected=False)

        state = BusState(connected=True)
        cp = self.cp
        if cp is None:
            return state

        try:
            status = cp.status()
            sc_status = cp.sc_status()
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Reading OSDP status failed: %s", exc)
            return state

        for idx, reader in enumerate(self.readers):
            if not status & (1 << idx):
                continue
            state.online.add(reader.address)
            if sc_status & (1 << idx):
                state.secure.add(reader.address)
            if reader.address not in self._identities:
                pd_id = cp.get_pd_id(reader.address)
                if _has_identity(pd_id):
                    self._identities[reader.address] = _format_identity(pd_id)

        state.identities = dict(self._identities)
        return state

    # ------------------------------------------------------------------ commands

    def submit_command(self, address: int, command: osdp.Command) -> bool:
        """Queue a command for a reader (blocking: takes the libosdp lock)."""
        if self.cp is None:
            return False
        return bool(self.cp.submit_command(address, command))
