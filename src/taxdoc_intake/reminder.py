"""The reminder email, from a fixed template. A person reads it and presses send.

The template's first line is ``Subject: ...``; the rest is the body. Placeholders use
``string.Template`` syntax: $client_name, $items, $year, $firm_name.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from string import Template

from . import models as m


def item_line(item: m.ChecklistItem) -> str:
    return f"  - Form {item.form_type} from {item.payer_name}"


def draft_key(client_id: str, missing: Sequence[m.ChecklistItem], template_text: str) -> str:
    """Stable identity of a reminder: same client, same missing items, same template.

    An unchanged key means no second draft is created on a re-run.
    """
    parts = [client_id, *sorted(f"{i.form_type}|{i.payer_name}" for i in missing)]
    parts.append(hashlib.sha256(template_text.encode()).hexdigest())
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def render(
    template_text: str,
    *,
    client: m.Client,
    missing: Sequence[m.ChecklistItem],
    year: int,
    firm_name: str,
) -> tuple[str, str]:
    """Return (subject, body)."""
    values = {
        "client_name": client.display_name.split()[0],
        "items": "\n".join(item_line(i) for i in missing),
        "year": str(year),
        "firm_name": firm_name,
    }
    first, _, rest = template_text.partition("\n")
    if not first.lower().startswith("subject:"):
        raise ValueError("reminder template must start with a 'Subject:' line")
    subject = Template(first.split(":", 1)[1].strip()).substitute(values)
    body = Template(rest.lstrip("\n")).substitute(values)
    return subject, body


NAME_SLOT = "{first_name}"


def check_draft(subject: str, body: str, missing: Sequence[m.ChecklistItem], year: int) -> str:
    """Why an AI-written draft cannot be used, or "" when it can.

    The rules decided what is missing; the draft must say exactly that. Every missing item
    has to be named, and the draft may carry no links, no addresses and no numbers other
    than the tax year and the ones inside the missing items' own names.
    """
    text = f"{subject}\n{body}"
    if not (10 <= len(subject) <= 120 and 80 <= len(body) <= 1500) or "\n" in subject:
        return "length"
    if body.count(NAME_SLOT) != 1 or "{" in text.replace(NAME_SLOT, ""):
        return "greeting"
    if any(mark in text for mark in ("$", "@", "http", "www.")):
        return "link_or_address"
    rest = text
    for item in missing:
        if item.form_type not in text or item.payer_name not in text:
            return "missing_item_not_named"
    allowed = [str(year), *(i.form_type for i in missing), *(i.payer_name for i in missing)]
    for token in sorted(allowed, key=len, reverse=True):
        rest = rest.replace(token, "")
    return "unexpected_number" if re.search(r"\d", rest) else ""


def fill_name(body: str, client: m.Client) -> str:
    """Put the client's first name into an AI-written body. The model never sees it."""
    return body.replace(NAME_SLOT, client.display_name.split()[0])
