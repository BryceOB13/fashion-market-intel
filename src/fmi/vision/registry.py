"""The greats: attributed profiles of fashion's defining thinkers.

Each profile is a structured record of one person's DOCUMENTED public
thinking -- exact quotes with sources, named frameworks traceable to primary
material (lectures, interviews, books). The registry matches a user's niche
or problem to the voices most worth consulting. It is a quotations-and-
frameworks reference, never an impersonation: consumers should present its
content as "what X said/argued, per [source]".
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from importlib import resources
from typing import Any

_TOKEN = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> set[str]:
    return set(_TOKEN.findall(text.lower()))


@dataclass(frozen=True)
class Great:
    name: str
    era: str
    roles: tuple[str, ...]
    niche_tags: tuple[str, ...]
    core_philosophy: str
    frameworks: tuple[dict[str, str], ...]
    quotes: tuple[dict[str, str], ...]
    consult_when: tuple[str, ...]
    market_hooks: tuple[str, ...]
    feature_hooks: tuple[str, ...]
    sources: tuple[dict[str, str], ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "era": self.era,
            "roles": list(self.roles),
            "niche_tags": list(self.niche_tags),
            "core_philosophy": self.core_philosophy,
            "frameworks": list(self.frameworks),
            "quotes": list(self.quotes),
            "consult_when": list(self.consult_when),
            "market_hooks": list(self.market_hooks),
            "feature_hooks": list(self.feature_hooks),
            "sources": list(self.sources),
        }

    def summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "era": self.era,
            "roles": list(self.roles),
            "niche_tags": list(self.niche_tags),
            "frameworks": [f["name"] for f in self.frameworks],
        }


def _profile(raw: dict[str, Any]) -> Great:
    return Great(
        name=raw["name"],
        era=raw.get("era", ""),
        roles=tuple(raw.get("roles", ())),
        niche_tags=tuple(raw.get("niche_tags", ())),
        core_philosophy=raw.get("core_philosophy", ""),
        frameworks=tuple(raw.get("frameworks", ())),
        quotes=tuple(raw.get("quotes", ())),
        consult_when=tuple(raw.get("consult_when", ())),
        market_hooks=tuple(raw.get("market_hooks", ())),
        feature_hooks=tuple(raw.get("feature_hooks", ())),
        sources=tuple(raw.get("sources", ())),
    )


class GreatsRegistry:
    """Loads the packaged profiles and matches them to niches."""

    def __init__(self, greats: list[Great]) -> None:
        self._greats = list(greats)

    @classmethod
    def load(cls) -> "GreatsRegistry":
        payload = json.loads(
            resources.files("fmi.vision").joinpath("greats.json").read_text("utf-8")
        )
        return cls([_profile(raw) for raw in payload["profiles"]])

    def __len__(self) -> int:
        return len(self._greats)

    def all(self) -> list[Great]:
        return list(self._greats)

    def get(self, name: str) -> Great | None:
        """Case-insensitive lookup; substrings match ("abloh", "kawakubo")."""
        wanted = name.strip().lower()
        if not wanted:
            return None
        for great in self._greats:
            if great.name.lower() == wanted:
                return great
        for great in self._greats:
            if wanted in great.name.lower():
                return great
        return None

    def find(self, niche: str, limit: int = 3) -> list[tuple[float, Great]]:
        """Rank profiles against a niche or problem statement.

        Tag matches outrank consult_when matches, which outrank body-text
        matches -- the tags are curated for exactly this lookup.
        """
        query = _tokens(niche)
        if not query:
            return []
        ranked: list[tuple[float, Great]] = []
        for great in self._greats:
            tag_tokens = _tokens(" ".join(great.niche_tags))
            consult_tokens = _tokens(" ".join(great.consult_when))
            body_tokens = _tokens(
                great.core_philosophy
                + " ".join(f["name"] + " " + f["summary"] for f in great.frameworks)
                + " ".join(great.market_hooks)
            )
            score = (
                3.0 * len(query & tag_tokens)
                + 2.0 * len(query & consult_tokens)
                + 1.0 * len(query & body_tokens)
            )
            if score > 0:
                ranked.append((score, great))
        ranked.sort(key=lambda pair: (-pair[0], pair[1].name))
        return ranked[: max(0, int(limit))]


__all__ = ["Great", "GreatsRegistry"]
