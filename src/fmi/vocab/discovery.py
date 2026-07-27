"""Discover garment attribute vocabulary from real text, rather than listing it.

WHY DISCOVERY AND NOT A HAND-WRITTEN LIST

A hand-authored lexicon only ever finds what its author thought to type.
The existing streetwear lexicon is 130 concepts and visibly skewed to
denim and sneakers, which is fine for that project and wrong for "the
whole world of fashion". Sellers and critics invent descriptive language
constantly (sun-faded, thrashed, cocooning, trompe-l'oeil, blown-out
crotch, hand-painted one-of-one), and the terms nobody thought to add are
exactly the early signal worth having.

So this module mines candidate attribute terms from text and only then
asks a human to curate. The Data Profile sheet's dim_term exists for this:
"Language can be queried as data while retaining exact source wording."

THE METHOD (no LLM required, so it is cheap, deterministic and auditable)

1. Anchor on garment nouns. An attribute is a thing said ABOUT a garment,
   so occurrences of jacket, jeans, tee, boot, coat, dress and friends are
   the anchors.
2. Take the modifier window immediately before each anchor, up to
   MAX_PHRASE tokens, since English puts attributes in front of the noun
   ("acid washed denim jacket", not "jacket denim washed acid").
3. Count each candidate phrase, and score its DISTINCTIVENESS: how much
   more often it appears next to a garment noun than in the corpus
   generally. A phrase like "really nice" is frequent but not distinctive;
   "acid washed" is both. That ratio is what separates attribute language
   from filler.
4. Keep candidates over a frequency floor with a distinctiveness floor,
   and record for each one its first and last appearance and the register
   it came from.

THREE REGISTERS, DELIBERATELY KEPT APART

The same garment is described differently depending on who is speaking:

    community  Reddit fashion subreddits, how wearers talk
    seller     resale listing titles and descriptions, how sellers sell
    editorial  collection reviews and first-party copy, how critics and
               houses describe intent

Register is stored per observation, never merged, because the whole
language-diffusion question in the Product Model sheet is whether a term
moves editorial -> community -> seller and with what lag. Averaging the
registers together would destroy the signal being measured.

FACETS

Discovered terms are assigned to facets (fit, silhouette, distressing,
decoration, material, construction, era, palette, condition) by nearest
seed anchor, so the taxonomy is grounded in real language but still
organised enough to query. Assignment is advisory and reversible: the
facet lives in a column, the exact source phrase is never altered.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable, Iterator

__all__ = [
    "FACET_SEEDS",
    "GARMENT_ANCHORS",
    "MAX_PHRASE",
    "REGISTERS",
    "CandidateTerm",
    "DiscoveryReport",
    "discover_terms",
    "extract_candidates",
    "normalize_term",
]

REGISTERS = ("community", "seller", "editorial")

# Longest modifier phrase considered. Three covers the vast majority of
# real attribute language ("hand painted", "acid washed", "blown out
# crotch") without drowning the counts in noise.
MAX_PHRASE = 3

# Garment nouns to anchor on. Deliberately broad across menswear,
# womenswear and unisex, and not restricted to the streetwear core, since
# the point is to cover all of fashion. Plural handled by the regex.
GARMENT_ANCHORS: tuple[str, ...] = (
    "jacket", "coat", "parka", "blazer", "bomber", "trench", "overcoat", "vest",
    "jeans", "denim", "trouser", "pant", "chino", "cargo", "short", "skirt",
    "dress", "gown", "jumpsuit", "romper", "overall",
    "tee", "shirt", "blouse", "top", "tank", "polo", "hoodie", "sweatshirt",
    "sweater", "knit", "cardigan", "jumper", "pullover", "fleece",
    "boot", "sneaker", "trainer", "loafer", "heel", "sandal", "clog", "mule",
    "bag", "tote", "clutch", "backpack", "belt", "scarf", "hat", "cap", "glove",
    "suit", "tuxedo", "kimono", "cape", "poncho", "corset", "bodice", "bra",
    "legging", "tight", "sock", "brief", "boxer", "lingerie", "slip",
)

# Seed anchors per facet. These are NOT the vocabulary; they are reference
# points that discovered terms get compared against. Keep them few and
# unambiguous so the comparison stays meaningful.
FACET_SEEDS: dict[str, tuple[str, ...]] = {
    "fit": ("oversized", "boxy", "slim fit", "cropped", "relaxed", "fitted", "baggy"),
    "silhouette": ("wide leg", "a line", "flared", "tapered", "straight leg",
                   "balloon", "cocoon", "peplum"),
    "distressing": ("distressed", "ripped", "thrashed", "faded", "acid washed",
                    "stone washed", "shredded", "blown out", "sun faded"),
    "decoration": ("hand painted", "embroidered", "beaded", "sequined", "studded",
                   "patchwork", "screen printed", "appliqued", "rhinestone"),
    "material": ("cashmere", "leather", "suede", "wool", "cotton", "silk", "linen",
                 "nylon", "denim", "corduroy", "shearling", "tweed"),
    "construction": ("selvedge", "raw hem", "double knee", "reinforced", "lined",
                     "unlined", "darted", "seam sealed", "hand stitched"),
    "era": ("vintage", "archive", "deadstock", "y2k", "nineties", "eighties",
            "seventies", "retro"),
    "palette": ("washed black", "off white", "earth tone", "monochrome", "tonal",
                "colorblock", "neon", "pastel"),
    "condition": ("deadstock", "new with tags", "gently used", "worn", "flawless",
                  "stained", "pilling"),
}

# Words that are frequent next to garments but carry no attribute meaning.
_STOP = frozenset("""
a an the this that these those my your his her its our their whose
is are was were be been being am
and or but if then than so as of in on at to for with from by about into
over under up down out off no not very really quite just too also
i you he she it we they me him them us
have has had do does did can could would should will shall may might must
new old good great nice cool best better worst more most less least
some any all both each other another same different such only own
one two three four five ten first second last next
what which who when where why how all more some like get got go going
buy sell sold selling bought price cheap expensive worth pay paid
size sizes fit fits wear wearing worn look looks looking
want need think know see saw say said
im ive dont doesnt didnt cant wont isnt arent wasnt werent thats theres
""".split())

_RX_TOKEN = re.compile(r"[a-z][a-z'-]*")
_RX_WS = re.compile(r"\s+")


def normalize_term(text: str) -> str:
    """Lowercase, strip punctuation runs, collapse whitespace and hyphens.

    Hyphens fold to spaces so "acid-washed" and "acid washed" are one
    term, which they are. The caller keeps the exact source phrase
    separately; this is only the lookup form (dim_term.term_normalized).
    """
    lowered = str(text).lower().replace("-", " ").replace("_", " ")
    tokens = _RX_TOKEN.findall(lowered)
    return _RX_WS.sub(" ", " ".join(tokens)).strip()


def _anchor_pattern() -> re.Pattern[str]:
    stems = "|".join(sorted(GARMENT_ANCHORS, key=len, reverse=True))
    return re.compile(rf"\b({stems})s?\b")


_RX_ANCHOR = _anchor_pattern()


@dataclass
class CandidateTerm:
    """One discovered candidate attribute phrase with its evidence counts."""

    term: str
    near_garment: int = 0
    corpus_total: int = 0
    registers: Counter = field(default_factory=Counter)
    first_seen: str | None = None
    last_seen: str | None = None
    examples: list[str] = field(default_factory=list)
    facet: str | None = None

    @property
    def distinctiveness(self) -> float:
        """How concentrated this phrase is around garment nouns.

        1.0 means it only ever appears next to a garment; near 0 means it
        is corpus filler that happens to sit near one sometimes.
        """
        if self.corpus_total <= 0:
            return 0.0
        # Clamped as a guard: this ratio is defined to be at most 1, and a
        # value above it would mean near-garment counts exceeded the
        # phrase's own corpus count. extract_candidates dedupes by position
        # to prevent that, and the clamp keeps the invariant true even if a
        # caller assembles counts by some other route.
        return min(1.0, self.near_garment / self.corpus_total)

    def as_row(self) -> dict:
        return {
            "term_normalized": self.term,
            "facet": self.facet,
            "near_garment": self.near_garment,
            "corpus_total": self.corpus_total,
            "distinctiveness": round(self.distinctiveness, 4),
            "registers": dict(self.registers),
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "example": self.examples[0] if self.examples else None,
        }


@dataclass
class DiscoveryReport:
    """What one discovery pass looked at and what it refused."""

    documents: int = 0
    anchor_hits: int = 0
    candidates_raw: int = 0
    candidates_kept: int = 0
    dropped_below_frequency: int = 0
    dropped_below_distinctiveness: int = 0
    dropped_all_stopwords: int = 0
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        data = dict(self.__dict__)
        data["notes"] = list(self.notes)
        return data


def extract_candidates(text: str) -> Iterator[tuple[str, str]]:
    """Yield (candidate_phrase, anchor_noun) from one document.

    For every garment noun, the preceding up-to-MAX_PHRASE tokens become
    candidates, longest first. A candidate made only of stopwords is not
    yielded; a candidate whose LAST token is a stopword is also skipped,
    because "of the" and "with a" are prepositional debris rather than
    attributes.
    """
    lowered = str(text).lower().replace("-", " ")
    # One text position yields a candidate ONCE, even when it sits before
    # several anchors. "trooper t shirt tee" has two anchors after the same
    # phrase, and counting it twice pushed near_garment above the phrase's
    # true corpus count, producing a distinctiveness of 2.0 for a ratio
    # that is defined to be at most 1.
    emitted: set[tuple[str, int]] = set()
    for match in _RX_ANCHOR.finditer(lowered):
        anchor = match.group(1)
        before = lowered[: match.start()]
        all_tokens = _RX_TOKEN.findall(before)
        tokens = all_tokens[-MAX_PHRASE:]
        if not tokens:
            continue
        # Index of the first token in the window, used to identify position.
        window_start = len(all_tokens) - len(tokens)
        for size in range(min(MAX_PHRASE, len(tokens)), 0, -1):
            phrase = tokens[-size:]
            if phrase[-1] in _STOP:
                continue
            # Trim leading filler so "a black jacket" yields "black" rather
            # than "a black", and "a t-shirt" collapses to a fragment short
            # enough to be dropped below. Without this the candidate list
            # fills with article debris that looks like vocabulary.
            while phrase and phrase[0] in _STOP:
                phrase = phrase[1:]
            if not phrase or all(tok in _STOP for tok in phrase):
                continue
            candidate = " ".join(phrase)
            if len(candidate) < 3:
                continue
            # Position of this phrase's first token in the document.
            position = window_start + (len(tokens) - len(phrase))
            key = (candidate, position)
            if key in emitted:
                continue
            emitted.add(key)
            yield (candidate, anchor)


def _facet_for(term: str) -> str | None:
    """Assign a facet by exact or substring match against the seeds.

    Deliberately conservative: a term that matches no seed gets None
    rather than a guess, so the uncurated tail is visible instead of
    being quietly filed under something plausible. Embedding-based
    assignment for the None tail lives in fmi.vocab.embed, which is
    optional.
    """
    for facet, seeds in FACET_SEEDS.items():
        for seed in seeds:
            if term == seed:
                return facet
    for facet, seeds in FACET_SEEDS.items():
        for seed in seeds:
            if seed in term or term in seed:
                return facet
    return None


def discover_terms(
    documents: Iterable[tuple[str, str, str | None]],
    *,
    min_frequency: int = 25,
    min_distinctiveness: float = 0.05,
    max_examples: int = 2,
) -> tuple[list[CandidateTerm], DiscoveryReport]:
    """Mine attribute vocabulary from (text, register, period) documents.

    period is any sortable stamp (a "2024-03" month works) used only to
    record first and last appearance, so a term's arrival can be dated.
    Returns candidates sorted by near-garment frequency, plus a report
    naming every filter that dropped something.
    """
    report = DiscoveryReport()
    counts: dict[str, CandidateTerm] = {}
    corpus_counts: Counter = Counter()

    for text, register, period in documents:
        if not text:
            continue
        report.documents += 1
        if register not in REGISTERS:
            raise ValueError(
                f"register must be one of {REGISTERS}; got {register!r}. "
                "Registers are kept apart on purpose: the diffusion "
                "question is whether a term moves between them."
            )
        # Corpus-wide phrase counts, for the distinctiveness denominator.
        tokens = _RX_TOKEN.findall(str(text).lower().replace("-", " "))
        for size in range(1, MAX_PHRASE + 1):
            for i in range(len(tokens) - size + 1):
                corpus_counts[" ".join(tokens[i : i + size])] += 1

        seen_here: set[str] = set()
        for candidate, _anchor in extract_candidates(text):
            report.anchor_hits += 1
            entry = counts.get(candidate)
            if entry is None:
                entry = CandidateTerm(term=candidate)
                counts[candidate] = entry
            entry.near_garment += 1
            if candidate not in seen_here:
                entry.registers[register] += 1
                seen_here.add(candidate)
            if period is not None:
                if entry.first_seen is None or period < entry.first_seen:
                    entry.first_seen = period
                if entry.last_seen is None or period > entry.last_seen:
                    entry.last_seen = period
            if len(entry.examples) < max_examples:
                snippet = str(text).strip()
                entry.examples.append(snippet[:160])

    report.candidates_raw = len(counts)
    kept: list[CandidateTerm] = []
    for term, entry in counts.items():
        entry.corpus_total = corpus_counts.get(term, entry.near_garment)
        if entry.near_garment < min_frequency:
            report.dropped_below_frequency += 1
            continue
        if entry.distinctiveness < min_distinctiveness:
            report.dropped_below_distinctiveness += 1
            continue
        entry.facet = _facet_for(term)
        kept.append(entry)

    kept.sort(key=lambda e: (-e.near_garment, e.term))
    report.candidates_kept = len(kept)
    report.notes.append(
        f"kept {len(kept)} of {report.candidates_raw} candidates at "
        f"min_frequency={min_frequency}, min_distinctiveness={min_distinctiveness}"
    )
    unfaceted = sum(1 for e in kept if e.facet is None)
    if unfaceted:
        report.notes.append(
            f"{unfaceted} kept terms matched no facet seed and are left "
            "unassigned rather than guessed; curate or run fmi.vocab.embed"
        )
    return kept, report
