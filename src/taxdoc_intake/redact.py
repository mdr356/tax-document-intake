"""Masking of taxpayer identifiers.

Two uses:
- ``mask_tin`` is applied at the moment a recipient TIN is captured, so the full value is
  never held in a model.
- ``scrub`` is applied at every output sink as a second layer. It also catches identifiers
  that arrive in places we do not control, such as client-supplied filenames.
"""

from __future__ import annotations

import re

# 123-45-6789 or 123 45 6789. Dashes or spaces are required: a bare 9-digit run is too
# ambiguous (EINs, account numbers) to mask blindly.
_SSN = re.compile(r"(?<!\d)(\d{3})[- ](\d{2})[- ](\d{4})(?!\d)")
# 12-3456789
_EIN = re.compile(r"(?<!\d)(\d{2})-(\d{7})(?!\d)")
_DIGITS = re.compile(r"\d")


def mask_tin(raw: str | None) -> str | None:
    """Return a recipient TIN masked to its last four digits, e.g. ``***-**-0042``.

    Accepts anything a form might carry (``123-45-6789``, ``123456789``, an already
    masked ``XXX-XX-6789``). Returns None when fewer than four digits are present,
    because a shorter tail identifies nothing and may be a misread.
    """
    if raw is None:
        return None
    digits = "".join(_DIGITS.findall(raw))
    if len(digits) < 4:
        return None
    return f"***-**-{digits[-4:]}"


def scrub(text: str, *, eins: bool = False) -> str:
    """Mask SSN-shaped strings in free text. With ``eins=True``, EIN-shaped strings too.

    Payer EINs are legitimate output in document results, so EIN masking is opt-in and is
    used only for text that leaves the process (AI triage).
    """
    out = _SSN.sub(lambda m: f"***-**-{m.group(3)}", text)
    if eins:
        out = _EIN.sub(lambda m: f"**-***{m.group(2)[-4:]}", out)
    return out


def mask_for_ai(text: str, names: tuple[str, ...] = (), limit: int = 3000) -> str:
    """What AI triage is allowed to see: no digits at all, and no client names."""
    out = scrub(text, eins=True)
    for name in names:
        for part in [name, *name.split()]:
            if len(part) > 1:
                out = re.sub(re.escape(part), "[client]", out, flags=re.IGNORECASE)
    return re.sub(r"\d", "#", out)[:limit]


def clean_suggestion(text: str, limit: int = 300) -> str:
    """Make AI-written advice safe to show a reviewer: one short line, no links, no SSNs.

    The model read text from an uploaded document, so its answer could repeat whatever
    that document says. Links are removed so a hostile upload cannot point staff anywhere.
    """
    out = re.sub(r"(https?://|www\.)\S+", "[link removed]", scrub(text), flags=re.IGNORECASE)
    out = " ".join(out.split())
    if len(out) <= limit:
        return out
    cut = out[:limit]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    # Stop at the last whole sentence that fits; failing that, at the last whole word.
    return cut[: end + 1] if end > limit // 3 else cut.rsplit(" ", 1)[0] + "…"


def contains_ssn(text: str) -> bool:
    """True when the text holds an unmasked SSN-shaped string."""
    return _SSN.search(text) is not None
