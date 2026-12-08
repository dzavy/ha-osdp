"""The list of cards allowed on a bus, and the unknown cards seen recently."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.util import dt as dt_util

from .const import CONF_CARD_ID, CONF_CARD_READERS, CONF_NAME, MAX_RECENT_CARDS


def normalize_card_id(card_id: str) -> str:
    """Canonical form of a card number for comparison and storage.

    Spaces are dropped and hex digits upper-cased, the way readers report them
    with the hexadecimal formats, so "04 a1 b2 c3" matches "04A1B2C3".
    """
    return "".join(str(card_id).split()).upper()


@dataclass(frozen=True)
class CardConfig:
    """One card in the list."""

    card_id: str
    name: str
    # Reader addresses the card may be used on; empty: every reader.
    readers: frozenset[int] = frozenset()

    def allowed_on(self, address: int) -> bool:
        return not self.readers or address in self.readers

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CardConfig:
        card_id = normalize_card_id(data[CONF_CARD_ID])
        return cls(
            card_id=card_id,
            name=data.get(CONF_NAME) or card_id,
            readers=frozenset(int(a) for a in data.get(CONF_CARD_READERS) or ()),
        )


@dataclass(frozen=True)
class RecentCard:
    """An unknown card that was presented to a reader."""

    card_id: str
    reader: str
    seen: datetime


class CardList:
    """Card lookups for the hub, and the unknown cards seen recently."""

    def __init__(self, cards: Iterable[dict[str, Any]] = ()) -> None:
        self._cards: dict[str, CardConfig] = {}
        self._recent: OrderedDict[str, RecentCard] = OrderedDict()
        self.update(cards)

    def update(self, cards: Iterable[dict[str, Any]]) -> None:
        """Replace the list (the stored options changed)."""
        self._cards = {c.card_id: c for c in map(CardConfig.from_dict, cards)}
        for card_id in self._cards:
            self._recent.pop(card_id, None)

    def __len__(self) -> int:
        return len(self._cards)

    def get(self, card_id: str) -> CardConfig | None:
        return self._cards.get(normalize_card_id(card_id))

    def check(self, card_id: str, address: int, reader_name: str) -> CardConfig | None:
        """The card if it may be used on this reader, else None.

        A card that isn't in the list at all is remembered, so it can be picked
        when adding a card.
        """
        card = self.get(card_id)
        if card is None:
            key = normalize_card_id(card_id)
            self._recent.pop(key, None)
            self._recent[key] = RecentCard(key, reader_name, dt_util.utcnow())
            while len(self._recent) > MAX_RECENT_CARDS:
                self._recent.popitem(last=False)
            return None
        return card if card.allowed_on(address) else None

    @property
    def recent(self) -> list[RecentCard]:
        """Unknown cards seen since the bus started, newest first."""
        return list(reversed(self._recent.values()))
