from __future__ import annotations

import re

from appart_scraper.domain.models import LeaseType

_COLOCATION_RE = re.compile(
    r"(?:\bcolocations?\b|\bcoloc\b|\bcolocataires?\b|\bcoliving\b|"
    r"\bchambre\s+[àa]\s+louer\b|\bchambre\s+meubl[ée]e\s+dans\b|\bflatshare\b|\bwg[\s\-]?(?:zimmer|chambre)?\b)",
    re.IGNORECASE,
)
_NEGATED_COLOC_RE = re.compile(
    r"(?:pas\s+de|aucune|sans|interdite?)\s+colocations?\b|"
    r"colocations?\s+(?:interdite|refus[ée]e|non\s+accept[ée]e)",
    re.IGNORECASE,
)

_SOUS_LOCATION_RE = re.compile(
    r"(?:\bsous[\s\-]locations?\b|\bsous[\s\-]louer\b|\bsous[\s\-]locataire\b|\bsublet\b|\bsublease\b)",
    re.IGNORECASE,
)
_NEGATED_SOUS_LOC_RE = re.compile(
    r"(?:pas\s+de|aucune|sans|interdite?)\s+sous[\s\-]locations?\b|"
    r"sous[\s\-]locations?\s+(?:interdite|refus[ée]e)",
    re.IGNORECASE,
)

_TEMPORARY_RE = re.compile(
    r"(?:\btemporaire\b|\bdur[ée]e\s+d[ée]termin[ée]e?\b|\b[àa]\s+court\s+terme\b|"
    r"\bshort[\s\-]term\b|\bpour\s+\d+\s+mois\s+uniquement\b|\bbail\s+de\s+dur[ée]e\s+limit[ée]e\b)",
    re.IGNORECASE,
)

_REPRISE_RE = re.compile(
    r"(?:\breprise\s+de\s+bail\b|\breprendre\s+le\s+bail\b|\bremise\s+de\s+bail\b|"
    r"\bremise\s+d['’]?appartement\b|\b[àa]\s+remettre\b|\bc[èe]de\s+(?:mon|le|notre)\s+bail\b|"
    r"\btransfert\s+de\s+bail\b|\brelocataire\b|\blease\s+takeover\b)",
    re.IGNORECASE,
)

_FURNISHED_RE = re.compile(
    r"(?:\bmeubl[ée]e?s?\b|\bfurnished\b)",
    re.IGNORECASE,
)
_NON_FURNISHED_RE = re.compile(
    r"(?:\bnon[\s\-]meubl[ée]e?s?\b|\bunfurnished\b|\bsans\s+meubles\b)",
    re.IGNORECASE,
)


def classify_listing(
    title: str,
    description: str = "",
    *,
    url: str = "",
    is_furnished_flag: bool = False,
    is_temporary_flag: bool = False,
) -> tuple[LeaseType, bool]:
    """Deterministically classify lease type and furnished status.

    Priority: COLOCATION > SOUS_LOCATION > TEMPORARY > REPRISE_DE_BAIL > STANDARD.
    """
    slug_hint = url.replace("-", " ").replace("/", " ") if url else ""
    text = f"{title}\n{description}\n{slug_hint}"

    # Furnished detection
    if is_furnished_flag:
        is_furnished = True
    elif _NON_FURNISHED_RE.search(text):
        is_furnished = False
    else:
        is_furnished = bool(_FURNISHED_RE.search(text))

    # Colocation check (ignoring explicit negations like "pas de colocation")
    cleaned_coloc = _NEGATED_COLOC_RE.sub(" ", text)
    if _COLOCATION_RE.search(cleaned_coloc):
        return LeaseType.COLOCATION, is_furnished

    # Sous-location check
    cleaned_sous = _NEGATED_SOUS_LOC_RE.sub(" ", text)
    if _SOUS_LOCATION_RE.search(cleaned_sous):
        return LeaseType.SOUS_LOCATION, is_furnished

    # Temporary lease check
    if is_temporary_flag or _TEMPORARY_RE.search(text):
        return LeaseType.TEMPORARY, is_furnished

    # Reprise de bail check
    if _REPRISE_RE.search(text):
        return LeaseType.REPRISE_DE_BAIL, is_furnished

    return LeaseType.STANDARD, is_furnished
