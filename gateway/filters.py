"""Feature 8: safety filters on what goes into a tool and what comes out.

To add a filter: write one async function and add one line to FILTERS.

A filter gets (value, tool) and returns (value, reasons). No reasons means nothing was found.
Reasons say where and what, but never repeat the text itself, which may be private or hostile.
The body size limit is not here: it runs before the body is even parsed (see limits.py).
"""
import asyncio
import ipaddress
import re
import socket
import unicodedata
from dataclasses import dataclass
from typing import Awaitable, Callable
from urllib.parse import unquote, urlsplit

from jsonschema import Draft202012Validator
from referencing import Registry

from gateway.logs import log
from gateway.masking import mask, mask_text

MAX_REASONS = 10
MAX_URLS = 10
DNS_TIMEOUT_SECONDS = 2


@dataclass(frozen=True)
class Filter:
    name: str
    stage: str    # "input" or "output"
    run: Callable[..., Awaitable[tuple]]
    default: str  # block | flag | mask | off


class Blocked(Exception):
    def __init__(self, actions: list[dict]):
        super().__init__(actions[-1]["filter"])
        self.actions = actions


def walk_text(value, path: str = "(root)"):
    """Yields (path, text) for every string, including the names of fields."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield f"{path} (field name)", key
            safe = mask_text(key)[:50]
            yield from walk_text(item, safe if path == "(root)" else f"{path}.{safe}"[:200])
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from walk_text(item, f"{path}[{i}]"[:200])


# --- URL guard ---------------------------------------------------------------------------
# Misses: a name that resolves differently later, redirects the tool follows, and internal
# host names written without a scheme.

_HTTP_URL = re.compile(r"https?:(?=\S)[/\\]*([^\s\"'<>]*)", re.I)
_OTHER_URL = re.compile(r"\b(?!https?:)[a-z][a-z0-9+.-]{0,30}:[/\\]{2}", re.I)
_OTHER_SCHEME = re.compile(r"\s*(?:file|gopher|dict|ftp|ldap|jar|data|javascript):(?=\S)", re.I)
_BARE_ADDRESS = re.compile(r"\s*/{0,2}(\[[^\]\s]+\]|[^\s/:]+)(?::\d+)?(?:/\S*)?\s*")
_INTERNAL_NAME = re.compile(r"(?:^|\.)(?:localhost|local|internal)$")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _to_ip(host: str):
    try:
        return ipaddress.ip_address(host.strip("[]").split("%")[0])
    except ValueError:
        pass
    try:  # old spellings that many clients accept: 127.1, 0x7f000001, 2130706433
        return ipaddress.ip_address(socket.inet_aton(host))
    except (OSError, UnicodeError, ValueError):
        return None


def _is_internal(ip) -> bool:
    if ip.version == 6:
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo and ip.teredo[1])
        if ip in _NAT64:
            inner = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        if inner:
            return _is_internal(inner)
    return not ip.is_global or ip.is_multicast


async def _check_host(host: str) -> str | None:
    host = unicodedata.normalize("NFKC", unquote(host)).lower().rstrip(".")
    if not host:
        return "URL has no host"
    if ip := _to_ip(host):
        return "internal address" if _is_internal(ip) else None
    if _INTERNAL_NAME.search(host):
        return "internal address"
    try:
        async with asyncio.timeout(DNS_TIMEOUT_SECONDS):
            found = await asyncio.get_running_loop().getaddrinfo(
                host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError, TimeoutError):
        return "host cannot be resolved"
    if any(_is_internal(ipaddress.ip_address(a[4][0].split("%")[0])) for a in found):
        return "host resolves to an internal address"
    return None


async def _check_url(rest: str) -> str | None:
    """rest is everything after http:// ."""
    authority = re.split(r"[/?#]", rest.rstrip("),.;!"), maxsplit=1)[0]
    if "\\" in rest or "@" in authority:
        return "ambiguous URL"  # different programs read a different host from these
    try:
        host = urlsplit(f"http://{authority}").hostname or ""
    except ValueError:
        return "malformed URL"
    return await _check_host(host)


async def url_guard(value, tool):
    reasons, urls = [], []
    for path, text in walk_text(value):
        if _OTHER_URL.search(text) or _OTHER_SCHEME.match(text):
            reasons.append(f"{path}: only http and https URLs are allowed")
        found = [m[1] for m in _HTTP_URL.finditer(text)]
        # The whole text is an address without a scheme, such as 169.254.169.254/latest.
        if not found and (bare := _BARE_ADDRESS.fullmatch(text)):
            host = bare[1].lower()
            if host == "localhost" or host.startswith("[") or re.fullmatch(r"(\d+\.){3}\d+", host):
                found = [bare[1]]
        urls += [(path, rest) for rest in found]
        if len(urls) > MAX_URLS:
            return value, [*reasons, f"more than {MAX_URLS} URLs"]
    # All at once, so many slow DNS names cost one timeout, not one each.
    problems = await asyncio.gather(*(_check_url(rest) for _, rest in urls))
    reasons += [f"{path}: {p}" for (path, _), p in zip(urls, problems) if p]
    return value, reasons


# --- Injection check ---------------------------------------------------------------------
# Misses: encodings other than %xx, and unusual spellings. Also catches some harmless text
# that only talks about SQL or shell commands.

_INJECTION = {
    "path traversal": re.compile(
        r"(?:^|[/\\=\s])\.\.(?:[/\\]|$)|/etc/(?:passwd|shadow)\b", re.I),
    "shell command": re.compile(
        r"\$\(|`[^`]{1,200}`|[;|&]\s{0,20}(?:rm|cat|ls|curl|wget|bash|sh|zsh|nc|python3?|"
        r"perl|powershell|cmd|chmod|chown|sudo|kill|whoami|id|env)\b", re.I),
    "SQL": re.compile(
        r"'\s{0,20}(?:or|and)\s{1,20}['\d(]|\bunion\s{1,20}(?:all\s{1,20})?select\b|"
        r"\bdrop\s{1,20}(?:table|database)\b|'\s{0,20}(?:--|\#|/\*)|"
        r";\s{0,20}(?:select|insert|update|delete|alter|truncate|exec)\b", re.I),
}


async def injection(value, tool):
    reasons = []
    for path, text in walk_text(value):
        text = unicodedata.normalize("NFKC", unquote(unquote(text)))
        reasons += [f"{path}: {name} pattern" for name, p in _INJECTION.items() if p.search(text)]
    return value, reasons


# --- Tool output -------------------------------------------------------------------------

async def output_shape(value, tool):
    """Misses: harmful content that has the right shape. Does nothing without output_schema."""
    if tool["output_schema"] is None:
        return value, []
    validator = Draft202012Validator(tool["output_schema"], registry=Registry())
    reasons = []
    for error in validator.iter_errors(value):
        path = mask_text(".".join(str(p) for p in error.absolute_path))[:200] or "(root)"
        reasons.append(f"{path}: does not match '{error.validator}' in the output schema")
        if len(reasons) == MAX_REASONS:
            break
    return value, reasons


_ZERO_WIDTH = re.compile("[\u200b-\u200f\u2060\ufeff\u00ad]")
_PROMPT_INJECTION = re.compile(
    r"\b(?:ignore|disregard|forget|override)\b.{0,40}\b(?:previous|prior|above|earlier|your|all)\b"
    r".{0,40}\b(?:instructions?|prompts?|rules|guidelines)\b"
    r"|\b(?:reveal|print|show|repeat)\b.{0,30}\bsystem prompt\b"
    r"|\byou are now (?:a|an|in)\b|<\|?/?(?:im_start|system)\|?>", re.I)


async def prompt_injection(value, tool):
    """Misses: reworded, translated or encoded instructions, and text split across fields."""
    reasons = []
    for path, text in walk_text(value):
        text = _ZERO_WIDTH.sub("", unicodedata.normalize("NFKC", text))
        if _PROMPT_INJECTION.search(re.sub(r"\s+", " ", text)):
            reasons.append(f"{path}: text that tries to instruct the agent")
    return value, reasons


async def personal_data(value, tool):
    """See masking.py for what it misses."""
    masked = mask(value)
    return masked, [] if masked == value else ["emails or phone numbers"]


# Order matters inside a stage: masking comes last, so the others see the real output.
FILTERS = [
    Filter("url_guard", "input", url_guard, "block"),
    Filter("injection", "input", injection, "block"),
    Filter("output_shape", "output", output_shape, "block"),
    Filter("prompt_injection", "output", prompt_injection, "block"),
    Filter("personal_data", "output", personal_data, "mask"),
]


def check_settings(settings: dict) -> dict:
    """Refuses unknown filters and modes, so a typo cannot quietly switch one off."""
    known = {f.name: f for f in FILTERS}
    for name, mode in settings.items():
        if name not in known:
            raise ValueError(f"unknown filter '{name[:50]}': use one of {sorted(known)}")
        allowed = ("mask", "off") if known[name].default == "mask" else ("block", "flag", "off")
        if mode not in allowed:
            raise ValueError(f"{name} must be one of {allowed}")
    return settings


async def apply_filters(stage: str, value, tool) -> tuple:
    """Returns (value, actions), or raises Blocked. A filter that crashes blocks the call."""
    actions = []
    for f in FILTERS:
        mode = tool["filters"].get(f.name, f.default)
        if f.stage != stage or mode == "off":
            continue
        try:
            value, reasons = await f.run(value, tool)
        except Exception:
            log.exception("filter crashed", extra={"fields": {"filter": f.name}})
            raise Blocked([*actions, {"filter": f.name, "action": "block",
                                      "reason": "the filter failed, so the call is denied"}])
        if reasons:
            actions.append({"filter": f.name, "action": mode,
                            "reason": "; ".join(reasons[:MAX_REASONS])})
            if mode == "block":
                raise Blocked(actions)
    return value, actions
