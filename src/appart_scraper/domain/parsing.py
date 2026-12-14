from __future__ import annotations

import math
import re
import unicodedata
from urllib.parse import urlparse

_WHITESPACE_RE = re.compile(r"\s+")
_CHF_NUMBER_RE = re.compile(r"(\d[\d\s'’`\u00a0.,]{1,12})")
_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")


def parse_chf_amount(text: str | None) -> int | None:
    """Parse a Swiss franc integer amount like `1'400.-` or `CHF 1 590.–`."""
    if not text:
        return None
    cleaned = text.replace("\u00a0", " ").replace("’", "'").replace("`", "'")
    match = _CHF_NUMBER_RE.search(cleaned)
    if not match:
        return None
    raw = match.group(1).strip()
    # Strip trailing Swiss price punctuation like ".-" or ".–"
    raw = re.sub(r"[.,][\-–—]+$", "", raw)
    # Remove thousand separators (spaces, apostrophes, and English 3-digit commas like 1,400)
    digits = raw.replace("'", "").replace(" ", "")
    digits = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", digits)
    # Handle decimal cents like 1400.00 or 1400,50
    if "." in digits or "," in digits:
        digits = digits.replace(",", ".")
        try:
            val = int(round(float(digits)))
            return val if val > 0 else None
        except ValueError:
            return None
    try:
        val = int(digits)
        return val if val > 0 else None
    except ValueError:
        return None


def parse_rent_text(text: str | None) -> tuple[int | None, int | None, int | None, bool]:
    """Parse rent breakdown from free-form Swiss French/English rental text.

    Returns (rent_net, rent_charges, rent_total_cc, charges_unknown).
    """
    if not text:
        return None, None, None, True

    normalized = (
        text.replace("\u00a0", " ")
        .replace("’", "'")
        .replace("`", "'")
    )
    lower = normalized.lower()

    # Pattern 1: Explicit Cogestim / régie breakdown:
    # "Loyer net CHF 1'430 / mois Charges CHF 160.– / mois Loyer brut CHF 1'590 / mois"
    # "Loyer mensuel net CHF 1'400.- + CHF 150.- forfait de charges"
    # "Loyer : CHF 1'400.- Charges : CHF 150.-"
    net_m = re.search(
        r"(?:loyer(?:\s+mensuel)?\s*net|net\s*rent|hors\s*charges)\s*[:\-]?\s*(?:chf|fr\.?)?\s*([\d',\s]+)",
        lower,
    )
    chg_m = re.search(
        r"(?:\+|charges(?:\s+mensuelles)?(?:\s*[:\-])?)\s*(?:chf|fr\.?)?\s*([\d',\s]+)(?:[.,][\-–—]+)?",
        lower,
    )
    brut_m = re.search(
        r"(?:loyer\s*brut|total\s*cc|loyer\s*total|gross\s*rent)\s*[:\-]?\s*(?:chf|fr\.?)?\s*([\d',\s]+)",
        lower,
    )

    rent_net = parse_chf_amount(net_m.group(1)) if net_m else None
    rent_charges = parse_chf_amount(chg_m.group(1)) if chg_m else None
    rent_brut = parse_chf_amount(brut_m.group(1)) if brut_m else None

    if rent_net is None and rent_charges is not None and rent_brut is None:
        bare_loyer_m = re.search(
            r"\bloyer(?:\s+mensuel)?\s*(?:[:\-]\s*(?:chf|fr\.?)?|(?:chf|fr\.?))\s*([\d',\s]+)",
            lower,
        )
        if bare_loyer_m:
            candidate_net = parse_chf_amount(bare_loyer_m.group(1))
            if candidate_net is not None and candidate_net >= 250:
                rent_net = candidate_net

    # Pattern 2: "CHF 1'400.-/mois (+120.- charges)" or "1400.- + 150.- charges"
    plus_chg_m = re.search(
        r"(?:chf|fr\.?)?\s*([\d'\s]{3,8})(?:[.,][\-–—]+)?\s*(?:/\s*mois)?\s*\(\s*\+\s*(?:chf|fr\.?)?\s*([\d'\s]{2,6})(?:[.,][\-–—]+)?\s*charges",
        lower,
    )
    if plus_chg_m:
        rent_net = parse_chf_amount(plus_chg_m.group(1))
        rent_charges = parse_chf_amount(plus_chg_m.group(2))

    # Avoid misinterpreting "charges incl." as numeric charges
    if re.search(r"charges?\s*(?:incl|comprises?|cc)", lower) and not plus_chg_m:
        if re.search(r"charges?\s*(?:incl|comprises?)", lower):
            # Only keep rent_charges if there was an explicit "+ 120 charges" or "charges CHF 120"
            if not re.search(r"charges?\s*[:\-]?\s*(?:chf|fr\.?)?\s*\d", lower):
                rent_charges = None

    if rent_brut is not None:
        if rent_net is not None and rent_charges is None and rent_brut >= rent_net:
            rent_charges = rent_brut - rent_net
        return rent_net, rent_charges, rent_brut, False

    if rent_net is not None and rent_charges is not None:
        return rent_net, rent_charges, rent_net + rent_charges, False

    # Pattern 3: Single amount with "charges comprises / charges incl. / cc / brut"
    has_cc_marker = bool(
        re.search(
            r"(?:charges?\s*comprises?|charges?\s*incl(?:\.|uses?)?|tout\s*compris|loyer\s*brut|\bcc\b)",
            lower,
        )
    )
    has_net_marker = bool(
        re.search(r"(?:\bnet\b|hors\s*charges|\bhc\b|\bexcl\.?\b)", lower)
    )

    if rent_net is not None and not has_cc_marker:
        return rent_net, rent_charges, None, True

    # Prefer currency- or "/mois"-anchored amount so street numbers / dates / room counts are not matched
    anchored_m = re.search(
        r"(?:chf|fr\.?)\s*(\d{1,3}(?:['\s,]\d{3})+|\d{3,5})(?:[.,][\-–—]+)?|"
        r"(?<!\d)(\d{1,3}(?:['\s,]\d{3})+|\d{3,5})(?:[.,][\-–—]+)?\s*(?:chf|fr\.?|/\s*mois)",
        lower,
    )
    if anchored_m:
        single = parse_chf_amount(anchored_m.group(1) or anchored_m.group(2))
    elif re.fullmatch(r"\s*[\d'\s.,\-–—]+\s*", normalized):
        single = parse_chf_amount(normalized)
    else:
        single = None

    if single is not None and single >= 250:
        if has_cc_marker and not has_net_marker:
            return None, None, single, False
        return single, None, None, True

    return None, None, None, True


def parse_rooms(text: str | None) -> float | None:
    """Parse room count like '2.5 pièces', '3,5 pces', '3 pcs'."""
    if not text:
        return None
    normalized = text.replace(",", ".")
    match = re.search(
        r"(\d+(?:\.\d+)?)\s*(?:pi[eè]ces?|pces?|pcs|rooms?|zi(?:mmer)?)\b",
        normalized,
        re.IGNORECASE,
    )
    if not match:
        match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*", normalized)
    if not match:
        return None
    try:
        val = float(match.group(1))
        return val if 0.5 <= val <= 20.0 else None
    except ValueError:
        return None


def parse_surface(text: str | None) -> float | None:
    """Parse surface in m2 like '55 m²', '68.5 m2', '50m2'."""
    if not text:
        return None
    normalized = text.replace(",", ".")
    match = re.search(
        r"(\d+(?:\.\d+)?)\s*(?:m\s*[²2]|sqm)\b",
        normalized,
        re.IGNORECASE,
    )
    if not match:
        match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*", normalized)
    if not match:
        return None
    try:
        val = float(match.group(1))
        return val if 5.0 <= val <= 1000.0 else None
    except ValueError:
        return None


def extract_postcode(text: str | None) -> str | None:
    """Extract a 4-digit Swiss postal code (1000-9999), avoiding years/ISO codes."""
    if not text:
        return None
    # Prefer NPA immediately followed by a locality name
    m = re.search(
        r"(?<!ISO\s)\b([1-9]\d{3})\s+"
        r"(?!(?:janvier|f[ée]vrier|mars|avril|mai|juin|juillet|ao[ûu]t|septembre|octobre|novembre|d[ée]cembre|"
        r"Engagement|Mentions|Copyright|CHF|Fr\.?|m2|m²|pi[eè]ces?|pces?)\b)"
        r"[A-ZÀ-Ÿ][A-Za-zÀ-ÿ\-']{2,}",
        text,
    )
    if m:
        return m.group(1)
    if len(text.strip()) <= 40:
        m2 = re.search(r"(?<!ISO\s)\b([1-9]\d{3})\b", text)
        return m2.group(1) if m2 else None
    return None


def normalize_commune(text: str | None) -> str:
    """Normalize Swiss municipality name for comparison & dedup."""
    if not text:
        return ""
    # Strip accents
    s = unicodedata.normalize("NFKD", text)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower().strip()
    # Remove postcode prefix/suffix and canton "vd" suffix
    s = re.sub(r"\b\d{4}\b", " ", s)
    s = re.sub(r"\bvd\b", " ", s)
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometers between two WGS84 coordinates."""
    r = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def sanitize_url(url: str | None) -> str | None:
    """Allow only clean http/https URLs without control characters."""
    if not url:
        return None
    cleaned = url.strip()
    if any(ord(ch) < 32 for ch in cleaned):
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return cleaned


def validate_email_address(email: str | None) -> str | None:
    """Validate email syntax and reject CR/LF header injection."""
    if not email:
        return None
    cleaned = email.strip()
    if "\r" in cleaned or "\n" in cleaned or len(cleaned) > 254:
        return None
    if not _EMAIL_RE.match(cleaned):
        return None
    return cleaned


def collapse_whitespace(text: str | None) -> str:
    """Normalize internal whitespace."""
    if not text:
        return ""
    return _WHITESPACE_RE.sub(" ", text).strip()
