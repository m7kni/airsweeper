"""Exact tag references shared by saved definition edits and History restoration."""

from zoneinfo import ZoneInfo

from airsweeper.viewer.errors import Problem
from airsweeper.viewer.query.parse import _LONGEST, _Reader


def rewrite(value: dict, old: set[str], new: str | None = None) -> dict | None:
    """Replace lower-case names, or return None if a reference has no replacement."""
    missing = False

    def replace(name: str) -> str:
        nonlocal missing
        if name.strip().lower() not in old:
            return name
        if new is None:
            missing = True
            return name
        return new

    def query(text: str) -> str:
        lower = text.lower()
        if "tag" not in lower or not any(name in lower for name in old):
            return text
        for part in reversed(_Reader(text, ZoneInfo("UTC")).split()):
            if part.name != "tag":
                continue
            name = replace(part.value.strip())
            if name == part.value.strip():
                continue
            if '"' in name:
                raise Problem("bad_tag", "A tag in a typed search cannot contain a double quote.")
            token = ("-" if part.exclude else "") + f'tag:"{name}"'
            text = text[: part.start] + token + text[part.end :]
        if new is not None and len(text) > _LONGEST:
            raise Problem("bad_filter", "This change would make a saved search too long.")
        return text

    def replace_list(names: list[str]) -> list[str]:
        changed = list(map(replace, names))
        return list(dict.fromkeys(changed)) if changed != names else names

    changed = value.copy()
    if "tag" in value:
        changed["tag"] = replace(value["tag"])
    if "filters" in value:
        address = value["filters"].copy()
        if "tag" in address:
            address["tag"] = replace_list(address["tag"])
        if "q" in address:
            address["q"] = list(map(query, address["q"]))
        changed["filters"] = address
    if "filter" in value:
        given = value["filter"].copy()
        for key in ("tags", "exclude_tags"):
            if key in given:
                given[key] = replace_list(given[key])
        changed["filter"] = given
    return None if missing else changed
