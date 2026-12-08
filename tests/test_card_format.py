"""Tests for card number formatting."""

from __future__ import annotations

import osdp
import pytest

from custom_components.osdp.card_format import CARD_FORMATS, format_card


def _wiegand26(facility: int, card: int) -> osdp.events.CardRead:
    payload = (facility << 16) | card
    even = bin(payload >> 12).count("1") & 1  # parity over the first 12 bits
    odd = 1 - (bin(payload & 0xFFF).count("1") & 1)
    value = (even << 25) | (payload << 1) | odd
    # OSDP sends the bits MSB first, left aligned in whole bytes.
    return osdp.events.CardRead(
        format=osdp.CardFormat.Wiegand, data=(value << 6).to_bytes(4, "big"), bits=26
    )


@pytest.mark.parametrize(
    ("card_format", "expected"),
    [
        ("decimal", None),
        ("wiegand_facility_card", "123:4567"),
        ("wiegand_card", "4567"),
    ],
)
def test_wiegand26(card_format: str, expected: str | None) -> None:
    event = _wiegand26(123, 4567)
    if card_format == "decimal":
        payload = (123 << 16) | 4567
        even = bin(payload >> 12).count("1") & 1
        odd = 1 - (bin(payload & 0xFFF).count("1") & 1)
        expected = str((even << 25) | (payload << 1) | odd)
    assert format_card(event, card_format) == expected


def test_32bit_uid() -> None:
    event = osdp.events.CardRead(
        format=osdp.CardFormat.Wiegand, data=bytes.fromhex("04A1B2C3")
    )
    assert format_card(event, "decimal") == str(0x04A1B2C3)
    assert format_card(event, "decimal_reversed") == str(0xC3B2A104)
    assert format_card(event, "hex") == "04A1B2C3"
    assert format_card(event, "hex_reversed") == "C3B2A104"
    # Not a known Wiegand length: falls back to the plain number.
    assert format_card(event, "wiegand_facility_card") == str(0x04A1B2C3)


def test_wiegand34_and_37() -> None:
    value34 = (0xABCD << 17) | (0x1234 << 1)
    event = osdp.events.CardRead(
        format=osdp.CardFormat.Wiegand,
        data=(value34 << 6).to_bytes(5, "big"),
        bits=34,
    )
    assert format_card(event, "wiegand_facility_card") == f"{0xABCD}:{0x1234}"

    value37 = (500 << 20) | (300000 << 1)
    event = osdp.events.CardRead(
        format=osdp.CardFormat.Wiegand,
        data=(value37 << 3).to_bytes(5, "big"),
        bits=37,
    )
    assert format_card(event, "wiegand_facility_card") == "500:300000"


def test_ascii_ignores_format() -> None:
    event = osdp.events.CardRead(format=osdp.CardFormat.ASCII, data=b"ABC123")
    for card_format in CARD_FORMATS:
        assert format_card(event, card_format) == "ABC123"
