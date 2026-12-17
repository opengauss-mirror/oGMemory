"""Compiled phone and ID number patterns for team-memory redaction."""
from __future__ import annotations

import re

NUMBER_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r'(?<!\d)(?:\+?86[ -]?)?1[3-9]\d[ -]?\d{4}[ -]?\d{4}(?!\d)'), '[手机号]'),
    (
        re.compile(
            r'(?<![A-Za-z0-9])[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])'
            r'(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?![A-Za-z0-9])'
        ),
        '[身份证号]',
    ),
)
