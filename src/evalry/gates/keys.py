"""The keys a verifier tries when checking a signed gate decision or audit bundle (plan §6, §9).

The server signs with one key, ``EVALRY_GATE_KEY``. Rotating it must not make every earlier signature fail, so whoever checks
signatures also lists the retired keys in ``EVALRY_GATE_KEYS_RETIRED`` (comma separated). Current key first, so a signature made
today matches at index 0 and anything higher is an old one.
"""

from collections.abc import Callable, Mapping, Sequence


def keys_from_env(env: Mapping[str, str]) -> list[bytes]:
    """The current key, then the retired ones. Blank entries are ignored; a key is never logged or echoed."""
    raw = [env.get("EVALRY_GATE_KEY", ""), *env.get("EVALRY_GATE_KEYS_RETIRED", "").split(",")]
    return [k.strip().encode() for k in raw if k.strip()]


def first_match(keys: Sequence[bytes], accepts: Callable[[bytes], bool]) -> int | None:
    """Index of the first key ``accepts`` says made the signature, or None. Every key is tried, so timing does not tell which."""
    found: int | None = None
    for i, key in enumerate(keys):
        if accepts(key) and found is None:
            found = i
    return found


def describe(index: int) -> str:
    return "the current key" if index == 0 else f"retired key #{index}"
