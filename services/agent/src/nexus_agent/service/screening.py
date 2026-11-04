"""Sanctions screening against the OpenSanctions "sanctions" collection.

One daily CSV (``targets.simple.csv``) consolidates OFAC SDN, UN, EU, UK, MOFCOM and other lists.
The file is cached on a volume and streamed row by row, so memory stays flat: normalised exact
matching covers Chinese and Latin names, fuzzy matching (rapidfuzz token-sort) only Latin names,
which are where spelling variants occur. A match is a lead for review, never a conclusion.
"""

from __future__ import annotations

import csv
import re
import time
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import httpx
from loguru import logger
from rapidfuzz import fuzz, process

from nexus_common.config import get_settings

#: Vessels, aircraft and crypto wallets cannot be a party in a KYC file.
PARTY_SCHEMAS = frozenset({"Person", "Organization", "Company", "LegalEntity", "PublicBody"})
_LEGAL_SUFFIXES = re.compile(
    r"(股份有限公司|有限责任公司|有限公司|集团|公司|co\.?,?\s*ltd\.?|company limited|limited|ltd\.?|inc\.?|"
    r"corporation|corp\.?|llc|plc|gmbh|s\.?a\.?)$",
    re.IGNORECASE,
)
_NON_WORD = re.compile(r"[\W_]+", re.UNICODE)
_CJK = re.compile(r"[一-鿿]")
_MIN_FUZZY_LEN = 8


class ScreeningUnavailable(RuntimeError):
    """No sanctions list could be downloaded and no cached copy exists."""


@dataclass(frozen=True, slots=True)
class Subject:
    name: str
    role: str


@dataclass(frozen=True, slots=True)
class Match:
    subject: Subject
    listed_name: str
    schema: str
    datasets: str
    countries: str
    score: float
    target_id: str

    @property
    def url(self) -> str:
        return f"https://www.opensanctions.org/entities/{self.target_id}/"


@dataclass(frozen=True, slots=True)
class ScreeningResult:
    screened: int
    matches: tuple[Match, ...]
    list_date: str


def normalise(name: str) -> str:
    text = unicodedata.normalize("NFKC", name).strip().lower()
    for _ in range(2):
        text = _LEGAL_SUFFIXES.sub("", text).strip(" ,.")
    return _NON_WORD.sub("", text)


def list_path() -> Path:
    """Path of a fresh-enough cached list, downloading it when missing or stale."""
    settings = get_settings()
    path = Path(settings.screening_cache_dir) / "targets.simple.csv"
    fresh = path.exists() and time.time() - path.stat().st_mtime < settings.screening_max_age_h * 3600
    if fresh:
        return path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(".part")
        with httpx.stream("GET", settings.screening_url, follow_redirects=True, timeout=120.0) as response:
            response.raise_for_status()
            with partial.open("wb") as handle:
                for chunk in response.iter_bytes(1 << 20):
                    handle.write(chunk)
        partial.replace(path)
    except (httpx.HTTPError, OSError) as exc:
        if path.exists():
            logger.warning("sanctions list refresh failed, using cached copy: {}", type(exc).__name__)
            return path
        raise ScreeningUnavailable(f"sanctions list unavailable: {type(exc).__name__}") from exc
    return path


def screen(subjects: Iterable[Subject], path: Path | None = None) -> ScreeningResult:
    settings = get_settings()
    source = path or list_path()
    by_key: dict[str, list[Subject]] = {}
    for subject in subjects:
        key = normalise(subject.name)
        if len(key) >= 2:
            by_key.setdefault(key, []).append(subject)
    latin = [key for key in by_key if not _CJK.search(key) and len(key) >= _MIN_FUZZY_LEN]

    matches: dict[tuple[str, str], Match] = {}
    with source.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            if row.get("schema") not in PARTY_SCHEMAS:
                continue
            names = [row.get("name") or "", *(row.get("aliases") or "").split(";")]
            for listed in names:
                key = normalise(listed)
                if len(key) < 2:
                    continue
                hits = [(key, 100.0)] if key in by_key else []
                if latin and not _CJK.search(key) and len(key) >= _MIN_FUZZY_LEN:
                    for candidate, score, _ in process.extract(
                        key, latin, scorer=fuzz.ratio, score_cutoff=settings.screening_fuzzy_cutoff, limit=5
                    ):
                        if candidate != key:
                            hits.append((candidate, float(score)))
                for subject_key, score in hits:
                    for subject in by_key[subject_key]:
                        found = (subject.name, row["id"])
                        if found not in matches or matches[found].score < score:
                            matches[found] = Match(
                                subject=subject,
                                listed_name=listed.strip(),
                                schema=row["schema"],
                                datasets=row.get("dataset") or "",
                                countries=row.get("countries") or "",
                                score=score,
                                target_id=row["id"],
                            )
    list_date = time.strftime("%Y-%m-%d", time.localtime(source.stat().st_mtime))
    ordered = sorted(matches.values(), key=lambda match: (-match.score, match.subject.name))
    return ScreeningResult(
        screened=len({s.name for v in by_key.values() for s in v}),
        matches=tuple(ordered),
        list_date=list_date,
    )
