"""Date markers shared by current-content projection and result ranking."""

import re
from datetime import datetime


ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_MONTHS = {alias: month for month, name in enumerate(
    "january february march april may june july august september october november december".split(), 1)
    for alias in (name, name[:3])}
_NAMED_DATE = re.compile(r"\b(\d{1,2}|[A-Za-z]+)\s+([A-Za-z]+|\d{1,2}),?\s+(\d{4})\b")


def date_tokens(text: str | None) -> set[str]:
    return set(ISO_DATE.findall(text or ""))


def project_when(value, content):
    named_dates = set()
    for first, second, year in _NAMED_DATE.findall(content):
        day, month = (first, second) if first.isdigit() else (second, first)
        try:
            named_dates.add(datetime(int(year), _MONTHS[month.casefold()], int(day)).date().isoformat())
        except (KeyError, ValueError):
            pass
    multiple = isinstance(value, (list, tuple, set))
    items = value if multiple else [value]
    supported = []
    for item in items:
        if not item:
            continue
        text = str(item)
        dates = date_tokens(text)
        if not dates:
            try:
                dates.add(datetime.fromisoformat(text).date().isoformat())
            except (OverflowError, ValueError):
                pass
        if text in content or dates and all(date in content or date in named_dates for date in dates):
            supported.append(item)
    return supported if multiple else next(iter(supported), None)
