# Vendored from ctfd-dabadaba-scrawl 1.0.0
# src/ctfd_scrawl/transliteration.py
# MIT License, Copyright (c) 2026 PoloTheFirst
# See docs/THIRD_PARTY.md for the full license text.

"""Bijective (100% lossless, reversible) cross-platform filename transliteration.

Survives Linux (ext4/btrfs/XFS), Windows (NTFS/exFAT/FAT32), and Discord without
silent character stripping or collisions. See ``docs/TRANSLITERATION.md`` for the
formal specification and proof of bijection.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

ESC = "\u241b"  # ␛ SYMBOL FOR ESCAPE
EMPTY_SENTINEL = f"{ESC}E"
WIN_RESERVED_PREFIX = f"{ESC}W"

FORBIDDEN_MAP: dict[str, str] = {
    "/": "\uff0f",   # ／
    "\\": "\uff3c",  # ＼
    ":": "\uff1a",   # ：
    "*": "\uff0a",   # ＊
    "?": "\uff1f",   # ？
    '"': "\uff02",   # ＂
    "<": "\uff1c",   # ＜
    ">": "\uff1e",   # ＞
    "|": "\uff5c",   # ｜
}
REVERSE_FORBIDDEN_MAP: dict[str, str] = {v: k for k, v in FORBIDDEN_MAP.items()}

TRAILING_MAP: dict[str, str] = {
    ".": "\uff0e",   # ．
    " ": "\u2423",   # ␣
}
REVERSE_TRAILING_MAP: dict[str, str] = {v: k for k, v in TRAILING_MAP.items()}

SUBSTITUTE_CHARS: frozenset[str] = frozenset(
    (*FORBIDDEN_MAP.values(), *TRAILING_MAP.values())
)

WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

COMPOUND_EXTENSIONS: tuple[str, ...] = (
    ".tar.gz",
    ".tar.bz2",
    ".tar.xz",
    ".tar.zst",
)
_SAFE_EXT_RE = re.compile(r"^\.[A-Za-z0-9][A-Za-z0-9._-]{0,30}$")
_UPPER_HEX = frozenset("0123456789ABCDEF")
MAX_COMPONENT_BYTES = 240


@dataclass(frozen=True, slots=True)
class SafeComponent:
    """Result of sanitizing a path component with an optional UTF-8 byte ceiling."""

    name: str
    truncated: bool
    original: str


def _is_control_char(ch: str) -> bool:
    code = ord(ch)
    return 0x00 <= code <= 0x1F or code == 0x7F


def is_windows_reserved_name(component: str) -> bool:
    """Return True if ``component`` collides with a Windows DOS device name."""
    if not component:
        return False
    stem = component.split(".", 1)[0].rstrip(" ").upper()
    return stem in WINDOWS_RESERVED_NAMES


def encode_bijective(value: str) -> str:
    """Losslessly encode ``value`` into a cross-platform filesystem-safe string.

    Invariant: ``decode_bijective(encode_bijective(s)) == s`` for all strings ``s``.
    """
    if value == "":
        return EMPTY_SENTINEL

    # Step 1: character-level injective encoding.
    out: list[str] = []
    for ch in value:
        if ch == ESC:
            out.append(ESC + ESC)
        elif ch in FORBIDDEN_MAP:
            out.append(FORBIDDEN_MAP[ch])
        elif ch in SUBSTITUTE_CHARS:
            out.append(ESC + ch)
        elif _is_control_char(ch):
            out.append(f"{ESC}{ord(ch):02X}")
        else:
            out.append(ch)
    encoded = "".join(out)

    # Step 2: replace contiguous trailing ASCII '.' and ' ' to satisfy NTFS and POSIX '.'/'..'.
    split_idx = len(encoded)
    while split_idx > 0 and encoded[split_idx - 1] in TRAILING_MAP:
        split_idx -= 1
    if split_idx < len(encoded):
        trailing = "".join(TRAILING_MAP[c] for c in encoded[split_idx:])
        encoded = encoded[:split_idx] + trailing

    # Step 3: guard Windows reserved device names (bare or before first '.').
    if is_windows_reserved_name(encoded):
        encoded = WIN_RESERVED_PREFIX + encoded

    return encoded


def decode_bijective(encoded: str) -> str:
    """Strictly invert :func:`encode_bijective`.

    Raises ``ValueError`` if ``encoded`` is not a canonical output of ``encode_bijective``.
    """
    if not encoded:
        raise ValueError("Encoded component cannot be empty")
    if encoded == EMPTY_SENTINEL:
        return ""

    body = encoded
    has_win_prefix = False
    if body.startswith(WIN_RESERVED_PREFIX):
        body = body[len(WIN_RESERVED_PREFIX) :]
        if not body or not is_windows_reserved_name(body):
            raise ValueError(f"Non-canonical Windows reserved prefix in {encoded!r}")
        has_win_prefix = True
    elif is_windows_reserved_name(body):
        raise ValueError(f"Unprefixed Windows reserved name in {encoded!r}")

    if body[-1] in TRAILING_MAP:
        raise ValueError(f"Unencoded trailing dot or space in {encoded!r}")

    out: list[str] = []
    i = 0
    length = len(body)
    seen_trailing_substitute = False

    while i < length:
        ch = body[i]
        if ch in FORBIDDEN_MAP or _is_control_char(ch):
            raise ValueError(f"Forbidden raw character {ch!r} in {encoded!r}")

        if ch in REVERSE_TRAILING_MAP:
            seen_trailing_substitute = True
            out.append(REVERSE_TRAILING_MAP[ch])
            i += 1
            continue

        if seen_trailing_substitute:
            raise ValueError(
                f"Unescaped trailing substitute before non-trailing char in {encoded!r}"
            )

        if ch == ESC:
            if i + 1 >= length:
                raise ValueError(f"Dangling escape marker in {encoded!r}")
            nxt = body[i + 1]
            if nxt == ESC:
                out.append(ESC)
                i += 2
            elif nxt in SUBSTITUTE_CHARS:
                out.append(nxt)
                i += 2
            elif i + 2 < length and nxt in _UPPER_HEX and body[i + 2] in _UPPER_HEX:
                code = int(body[i + 1 : i + 3], 16)
                if not (0x00 <= code <= 0x1F or code == 0x7F):
                    raise ValueError(f"Non-control hex escape {body[i:i+3]!r} in {encoded!r}")
                out.append(chr(code))
                i += 3
            else:
                raise ValueError(f"Invalid escape sequence at index {i} in {encoded!r}")
        elif ch in REVERSE_FORBIDDEN_MAP:
            out.append(REVERSE_FORBIDDEN_MAP[ch])
            i += 1
        else:
            out.append(ch)
            i += 1

    decoded = "".join(out)
    if has_win_prefix and not is_windows_reserved_name(body):
        raise ValueError(f"Invalid Windows reserved encoding {encoded!r}")
    return decoded


def _tokenize_encoded(encoded: str) -> list[str]:
    """Split a canonical encoded string into indivisible tokens for safe byte truncation."""
    tokens: list[str] = []
    i = 0
    length = len(encoded)
    if encoded.startswith(WIN_RESERVED_PREFIX):
        tokens.append(WIN_RESERVED_PREFIX)
        i = len(WIN_RESERVED_PREFIX)
    while i < length:
        ch = encoded[i]
        if ch == ESC and i + 1 < length:
            nxt = encoded[i + 1]
            if nxt == ESC or nxt in SUBSTITUTE_CHARS or nxt == "E":
                tokens.append(encoded[i : i + 2])
                i += 2
                continue
            if i + 2 < length and nxt in _UPPER_HEX and encoded[i + 2] in _UPPER_HEX:
                tokens.append(encoded[i : i + 3])
                i += 3
                continue
        tokens.append(ch)
        i += 1
    return tokens


def extract_safe_extension(raw: str) -> str:
    """Extract a recognized compound or short ASCII extension to preserve on truncation."""
    lower = raw.lower()
    for compound in COMPOUND_EXTENSIONS:
        if lower.endswith(compound) and len(raw) > len(compound):
            return raw[-len(compound) :]
    dot_idx = raw.rfind(".")
    if dot_idx > 0:
        ext = raw[dot_idx:]
        if _SAFE_EXT_RE.fullmatch(ext):
            return ext
    return ""


def safe_path_component(
    raw: str,
    *,
    max_bytes: int = MAX_COMPONENT_BYTES,
    preserve_extension: bool = False,
) -> SafeComponent:
    """Encode a single path component losslessly, truncating deterministically if > ``max_bytes``."""
    if max_bytes < 32:
        raise ValueError("max_bytes must be at least 32")

    encoded = encode_bijective(raw)
    if len(encoded.encode("utf-8")) <= max_bytes:
        return SafeComponent(name=encoded, truncated=False, original=raw)

    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    ext = extract_safe_extension(raw) if preserve_extension else ""
    suffix = f"~{digest}{ext}"
    suffix_bytes = len(suffix.encode("utf-8"))
    if suffix_bytes >= max_bytes:
        suffix = f"~{digest}"
        suffix_bytes = len(suffix.encode("utf-8"))

    budget = max_bytes - suffix_bytes
    kept: list[str] = []
    used = 0
    for token in _tokenize_encoded(encoded):
        token_bytes = len(token.encode("utf-8"))
        if used + token_bytes > budget:
            break
        kept.append(token)
        used += token_bytes

    candidate = "".join(kept) + suffix
    if is_windows_reserved_name(candidate):
        # Prefix with ESC+W if truncation somehow produced a reserved stem; shrink by 4 bytes if needed.
        candidate = WIN_RESERVED_PREFIX + candidate
        while len(candidate.encode("utf-8")) > max_bytes and kept:
            kept.pop()
            candidate = WIN_RESERVED_PREFIX + "".join(kept) + suffix

    return SafeComponent(name=candidate, truncated=True, original=raw)


def safe_category_dir_name(category: str, *, max_bytes: int = MAX_COMPONENT_BYTES) -> SafeComponent:
    """Lowercase and transliterate a CTFd category directory name."""
    cleaned = category.strip().lower()
    if not cleaned:
        cleaned = "uncategorized"
    return safe_path_component(cleaned, max_bytes=max_bytes, preserve_extension=False)


def safe_challenge_dir_name(name: str, *, max_bytes: int = MAX_COMPONENT_BYTES) -> SafeComponent:
    """Transliterate a CTFd challenge directory name while preserving original casing."""
    cleaned = name.strip()
    if not cleaned:
        cleaned = "unnamed-challenge"
    return safe_path_component(cleaned, max_bytes=max_bytes, preserve_extension=False)
