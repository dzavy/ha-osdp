"""Constants for the OSDP integration."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.const import Platform

DOMAIN = "osdp"

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.EVENT, Platform.SENSOR]

# Config entry data
CONF_PORT = "port"
CONF_BAUDRATE = "baudrate"
CONF_CONTROLLER_NAME = "controller_name"

# Config entry options
CONF_READERS = "readers"
CONF_ADDRESS = "address"
CONF_NAME = "name"
CONF_SCBK = "scbk"
CONF_DOOR = "door"
CONF_CARD_FORMAT = "card_format"
# Reader option: the key in CONF_SCBK is still to be installed on the reader,
# which is in install mode (on the default key SCBK-D) until then.
CONF_INSTALL_MODE = "install_mode"

# Config entry options: the cards allowed on the bus.
CONF_CARDS = "cards"
CONF_CARD_ID = "card_id"
# Addresses of the readers a card may be used on; empty or missing: all readers.
CONF_CARD_READERS = "readers"

# How many recently scanned unknown cards to offer when adding a card.
MAX_RECENT_CARDS = 10

# Option of the old (removed) "attribute scans to user" setting.
CONF_RUN_AS_USER = "run_as_user"

# Entity domains a reader can be linked to as its door.
DOOR_DOMAINS = ["lock", "cover", "switch"]

DEFAULT_BAUDRATE = 115200
DEFAULT_CONTROLLER_NAME = "OSDP Controller"
COMMON_BAUDRATES = [9600, 19200, 38400, 57600, 115200, 230400]

# OSDP addresses are 0..126; 0x7F (127) is the broadcast address.
MIN_ADDRESS = 0
MAX_ADDRESS = 126

# Secure Channel Base Key: 16 bytes, entered as 32 hex characters.
SCBK_HEX_LENGTH = 32
# How long to wait for a reader to acknowledge a new key.
KEYSET_TIMEOUT = 15

UPDATE_INTERVAL = timedelta(seconds=5)

# Event fired on the HA bus for every card read / key press (kept for
# backward compatibility with existing device triggers and automations).
EVENT_OSDP = "osdp_event"
EVENT_TYPE_TAG_SCANNED = "tag_scanned"
EVENT_TYPE_KEYPRESS = "keypress"
EVENT_TYPE_ACCESS_GRANTED = "access_granted"
EVENT_TYPE_ACCESS_DENIED = "access_denied"

# Access decision for a card, from the bus's card list.
ACCESS_GRANTED = "granted"
ACCESS_DENIED = "denied"


def signal_reader_event(entry_id: str, address: int) -> str:
    """Dispatcher signal used to deliver PD events to entities."""
    return f"{DOMAIN}_{entry_id}_{address}_event"


def controller_identifier(entry_id: str) -> tuple[str, str]:
    """Device registry identifier of the controller (bus) device."""
    return (DOMAIN, f"controller_{entry_id}")


def reader_identifier(entry_id: str, address: int) -> tuple[str, str]:
    """Device registry identifier of a reader (PD) device."""
    return (DOMAIN, f"reader_{entry_id}_{address}")
