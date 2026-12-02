"""Match a client's documents against the checklist of what they were expected to send.

Rules:
- An accepted document satisfies an item when form type and payer EIN match, falling back
  to an exact match on the normalized payer name. There is no fuzzy matching.
- A flagged document never satisfies an item. If it can be tied to one, that item is
  'in_review' and is not chased as missing.
- Duplicates are ignored.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from . import models as m
from .validate import PAYER_EIN_FIELD, PAYER_NAME_FIELD, parse_ein

_SUFFIXES = {"LLC", "INC", "CO", "CORP", "CORPORATION", "LTD", "LP", "LLP", "COMPANY"}
_NON_ALNUM = re.compile(r"[^A-Z0-9 ]")


def normalize_name(name: str | None) -> str:
    """Uppercase, drop punctuation and trailing legal suffixes, collapse spaces."""
    if not name:
        return ""
    words = _NON_ALNUM.sub(" ", name.upper()).split()
    while words and words[-1] in _SUFFIXES:
        words.pop()
    return " ".join(words)


def _payer(doc: m.DocumentResult) -> tuple[str | None, str]:
    ein_field = PAYER_EIN_FIELD.get(doc.form_type or "")
    name_field = PAYER_NAME_FIELD.get(doc.form_type or "")
    ein = doc.fields[ein_field].value if ein_field and ein_field in doc.fields else None
    name = doc.fields[name_field].value if name_field and name_field in doc.fields else None
    return parse_ein(ein), normalize_name(name)


def _find_item(
    doc: m.DocumentResult, items: list[m.ChecklistItem], taken: set[int]
) -> int | None:
    ein, name = _payer(doc)
    candidates = [
        i for i, item in enumerate(items) if i not in taken and item.form_type == doc.form_type
    ]
    if ein:
        for i in candidates:
            if items[i].payer_ein and parse_ein(items[i].payer_ein) == ein:
                return i
    if name:
        for i in candidates:
            if normalize_name(items[i].payer_name) == name:
                return i
    return None


def reconcile_client(
    client: m.Client, items: Iterable[m.ChecklistItem], docs: Iterable[m.DocumentResult]
) -> m.ClientSummary:
    items = [i for i in items if i.client_id == client.client_id]
    docs = sorted((d for d in docs if d.client_id == client.client_id), key=lambda d: d.sha256)
    state: dict[int, tuple[str, str]] = {}
    unexpected: list[str] = []
    flagged: list[str] = []

    for doc in docs:
        if doc.status == m.ACCEPTED:
            index = _find_item(doc, items, set(state))
            if index is None:
                unexpected.append(doc.sha256)
            else:
                state[index] = ("received", doc.sha256)

    for doc in docs:
        if doc.status != m.NEEDS_REVIEW:
            continue
        flagged.append(doc.sha256)
        if doc.form_type:
            index = _find_item(doc, items, set(state))
            if index is None:
                # Payer could not be read reliably: hold the only open item of this type.
                open_same_type = [
                    i
                    for i, item in enumerate(items)
                    if i not in state and item.form_type == doc.form_type
                ]
                index = open_same_type[0] if len(open_same_type) == 1 else None
            if index is not None:
                state[index] = ("in_review", doc.sha256)

    matches = tuple(
        m.ItemMatch(item, *state.get(i, ("missing", None))) for i, item in enumerate(items)
    )
    missing_required = any(x.state == "missing" and x.item.required for x in matches)
    if flagged:
        status = m.CLIENT_NEEDS_REVIEW
    elif missing_required:
        status = m.CLIENT_WAITING
    else:
        status = m.CLIENT_COMPLETE
    return m.ClientSummary(
        client=client,
        status=status,
        matches=matches,
        unexpected=tuple(unexpected),
        needs_review=tuple(flagged),
    )
