"""Collapse challenges the archive holds twice under different categories.

The archive can contain the same challenge in two category folders, for example
dfir/The_Assailant and forensics/The_Assailant. Both folders stay on disk; every
list shows one row and reports the duplicate instead. Read-only by design.
"""

Key = tuple[str, str, str]


def order(key: Key) -> tuple[str, str, str, str]:
    """Deterministic key order: category casefolded, then name, then the raw key."""
    return (key[1].casefold(), key[2], key[0], key[1])


def groups(catalog: dict) -> dict[tuple[str, str], tuple[tuple, ...]]:
    """Map every (event, casefolded name) held by two or more keys to those keys.

    The keys inside a group are sorted by `order`, so the result does not depend on
    the insertion order of `catalog`. A name that occurs once is not reported.
    """
    by_name: dict[tuple[str, str], list[tuple]] = {}
    for key in catalog:
        by_name.setdefault((key[0], key[2].casefold()), []).append(key)
    return {group: tuple(sorted(keys, key=order))
            for group, keys in sorted(by_name.items()) if len(keys) > 1}


def winner(catalog: dict, collided) -> tuple:
    """Choose the one key a list keeps for a single collision group.

    The rule, applied in order: a key whose challenge has at least one handout wins
    over one without handouts; then the category that sorts first case-insensitively
    wins; then the raw key decides. A key the catalog does not hold counts as having
    no handouts, and an empty group returns (), so this never raises.
    """
    def rank(key: Key) -> tuple:
        challenge = catalog.get(key)
        handouts = getattr(challenge, "handouts", ()) if challenge is not None else ()
        return (0 if handouts else 1, key[1].casefold(), key[0], key[1], key[2])

    return min(collided, key=rank, default=())


def collapse(catalog: dict) -> dict:
    """Return the catalog without losing duplicates; kept entries stay the same objects.

    Output order follows `order`, so it is stable for any insertion order of `catalog`.
    """
    dropped = set()
    for keys in groups(catalog).values():
        keep = winner(catalog, keys)
        dropped.update(key for key in keys if key != keep)
    return {key: catalog[key] for key in sorted(catalog, key=order) if key not in dropped}


def report(catalog: dict) -> list[str]:
    """Describe every collision as "event/Name: keep category, also category" lines, sorted."""
    lines = []
    for keys in groups(catalog).values():
        keep = winner(catalog, keys)
        also = ", ".join(key[1] for key in keys if key != keep)
        lines.append(f"{keep[0]}/{keep[2]}: keep {keep[1]}, also {also}")
    return sorted(lines)
