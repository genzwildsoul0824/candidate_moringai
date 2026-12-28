"""Hides emails and phone numbers in text and JSON.

Misses: names, postal addresses, numbers written without separators or a leading +
(they look like ordinary IDs), and anything disguised, such as "one at example dot com".
"""
import re

# Repeats are bounded so a long hostile string cannot make matching slow.
_EMAIL = re.compile(r"[\w.+%-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){1,8}")
_PHONE = re.compile(
    r"(?<!\w)(?:"
    r"\+\d[\d ().-]{6,18}\d"                                       # +44 20 7946 0000
    r"|(?:\d{1,3}[ .-])?(?:\(\d{3}\) ?|\d{3}[ .-])\d{3}[ .-]\d{4}"  # (555) 010-0102
    r")(?!\w)")


def mask_text(text: str) -> str:
    return _PHONE.sub("[phone]", _EMAIL.sub("[email]", text))


def mask(value):
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, list):
        return [mask(v) for v in value]
    if isinstance(value, dict):
        masked = {}
        for key, item in value.items():
            name = unique = mask_text(key)
            n = 2
            while unique in masked:  # two emails used as field names must not overwrite each other
                unique, n = f"{name}#{n}", n + 1
            masked[unique] = mask(item)
        return masked
    return value
