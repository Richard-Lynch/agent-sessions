"""Cycle-safe walks over managed session records."""

from agent_sessions.sessions import Record


def parent_of(records: dict[str, Record], uuid: str) -> str | None:
    record = records.get(uuid)
    parent = record.crew.parent if record and record.crew else None
    return parent if parent in records else None


def children_of(records: dict[str, Record], uuid: str) -> list[str]:
    if uuid not in records:
        return []
    return [key for key, record in records.items() if record.crew and record.crew.parent == uuid]


def descendants_of(records: dict[str, Record], uuid: str) -> list[str]:
    seen = {uuid}
    result: list[str] = []

    stack = list(reversed(children_of(records, uuid)))
    while stack:
        child = stack.pop()
        if child not in seen:
            seen.add(child)
            result.append(child)
            stack.extend(reversed(children_of(records, child)))
    return result


def ancestors_of(records: dict[str, Record], uuid: str) -> list[str]:
    seen = {uuid}
    result: list[str] = []
    parent = parent_of(records, uuid)
    while parent is not None and parent not in seen:
        result.append(parent)
        seen.add(parent)
        parent = parent_of(records, parent)
    return result


def siblings_of(records: dict[str, Record], uuid: str) -> list[str]:
    parent = parent_of(records, uuid)
    return [child for child in children_of(records, parent) if child != uuid] if parent else []


def team_of(records: dict[str, Record], uuid: str) -> list[str]:
    return [uuid, *descendants_of(records, uuid)] if uuid in records else []


def in_lineage(records: dict[str, Record], caller: str, target: str) -> bool:
    if caller not in records or target not in records:
        return False
    return target in [
        caller,
        *ancestors_of(records, caller),
        *descendants_of(records, caller),
        *siblings_of(records, caller),
    ]


def problems(records: dict[str, Record]) -> tuple[list[str], list[str]]:
    orphans = [
        key
        for key, record in records.items()
        if record.crew and record.crew.parent and record.crew.parent not in records
    ]
    cycles: set[str] = set()
    for key in records:
        seen: list[str] = []
        current: str | None = key
        while current is not None and current not in seen:
            seen.append(current)
            current = parent_of(records, current)
        if current is not None:
            cycles.update(seen[seen.index(current) :])
    return sorted(cycles), sorted(orphans)
