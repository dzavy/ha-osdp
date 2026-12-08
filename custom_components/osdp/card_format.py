"""Turn the raw bits of a card read into the card number shown in Home Assistant."""

from __future__ import annotations

import logging

import osdp

_LOGGER = logging.getLogger(__name__)

FORMAT_DECIMAL = "decimal"
FORMAT_DECIMAL_REVERSED = "decimal_reversed"
FORMAT_HEX = "hex"
FORMAT_HEX_REVERSED = "hex_reversed"
FORMAT_WIEGAND_FACILITY_CARD = "wiegand_facility_card"
FORMAT_WIEGAND_CARD = "wiegand_card"

CARD_FORMATS = [
    FORMAT_DECIMAL,
    FORMAT_DECIMAL_REVERSED,
    FORMAT_HEX,
    FORMAT_HEX_REVERSED,
    FORMAT_WIEGAND_FACILITY_CARD,
    FORMAT_WIEGAND_CARD,
]
DEFAULT_CARD_FORMAT = FORMAT_DECIMAL

# Known Wiegand layouts by length: (leading parity bits, facility code bits,
# card number bits). Every layout ends with one trailing parity bit.
_WIEGAND_LAYOUTS: dict[int, tuple[int, int, int]] = {
    26: (1, 8, 16),  # HID H10301
    34: (1, 16, 16),  # HID H10306
    35: (2, 12, 20),  # HID Corporate 1000 (company ID as the facility code)
    37: (1, 16, 19),  # HID H10304
}


def _bits_value(data: bytes, bits: int) -> int:
    """The card bits as an unsigned integer (OSDP sends them MSB first, left aligned)."""
    nbytes = (bits + 7) // 8
    return int.from_bytes(data[:nbytes], "big") >> (nbytes * 8 - bits)


def _reverse_bytes(value: int, bits: int) -> int:
    nbytes = (bits + 7) // 8
    return int.from_bytes(value.to_bytes(nbytes, "big"), "little")


def _hex(value: int, bits: int) -> str:
    return f"{value:0{(bits + 3) // 4}X}"


def format_card(event: osdp.events.CardRead, card_format: str) -> str:
    """Format a card read as text according to the reader's card number format."""
    if event.format == osdp.CardFormat.ASCII:
        return event.data.decode("ascii", "replace")

    bits = event.bits if event.bits is not None else len(event.data) * 8
    if bits <= 0:
        return ""
    value = _bits_value(event.data, bits)

    if card_format == FORMAT_HEX:
        return _hex(value, bits)
    if card_format == FORMAT_HEX_REVERSED:
        return _hex(_reverse_bytes(value, bits), bits)
    if card_format == FORMAT_DECIMAL_REVERSED:
        return str(_reverse_bytes(value, bits))
    if card_format in (FORMAT_WIEGAND_FACILITY_CARD, FORMAT_WIEGAND_CARD):
        if (layout := _WIEGAND_LAYOUTS.get(bits)) is None:
            _LOGGER.debug(
                "No known Wiegand layout for a %s-bit card; using its decimal value",
                bits,
            )
            return str(value)
        _, fc_bits, cn_bits = layout
        card = (value >> 1) & ((1 << cn_bits) - 1)
        facility = (value >> (1 + cn_bits)) & ((1 << fc_bits) - 1)
        if card_format == FORMAT_WIEGAND_CARD:
            return str(card)
        return f"{facility}:{card}"
    return str(value)
