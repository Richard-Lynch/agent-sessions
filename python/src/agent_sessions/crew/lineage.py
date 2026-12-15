"""Cycle-safe walks over managed session records."""

from agent_sessions.sessions import Record


def _managed(records: dict[str, Record], uuid: str | None) -> bool:
    record = records.get(uuid) if uuid is not None else None
    return record is not None and not record.conflict


def parent_of(records: dict[str, Record], uuid: str) -> str | None:
    record = records.get(uuid)
    parent = record.crew.parent if record and not record.conflict and record.crew else None
    return parent if _managed(records, parent) else None


def children_of(records: dict[str, Record], uuid: str) -> list[str]:
    if not _managed(records, uuid):
        return []
    return [
        key
        for key, record in records.items()
        if not record.conflict and record.crew and record.crew.parent == uuid
    ]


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
    return [uuid, *descendants_of(records, uuid)] if _managed(records, uuid) else []


def team_root_of(records: dict[str, Record], uuid: str) -> str:
    """The root of `uuid`'s team: the top ancestor reached without crossing an independent child."""
    root = uuid
    seen = {uuid}
    while True:
        record = records.get(root)
        if record is None or record.conflict or record.crew is None or record.crew.independent:
            return root
        parent = parent_of(records, root)
        if parent is None or parent in seen:
            return root
        seen.add(parent)
        root = parent


def in_lineage(records: dict[str, Record], caller: str, target: str) -> bool:
    if not _managed(records, caller) or not _managed(records, target):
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
        if not record.conflict
        and record.crew
        and record.crew.parent
        and not _managed(records, record.crew.parent)
    ]
    cycles: set[str] = set()
    completed: set[str] = set()
    for key in records:
        if not _managed(records, key) or key in completed:
            continue
        path: list[str] = []
        indices: dict[str, int] = {}
        current: str | None = key
        while current is not None and current not in completed and current not in indices:
            indices[current] = len(path)
            path.append(current)
            current = parent_of(records, current)
        if current is not None and current in indices:
            cycles.update(path[indices[current] :])
        completed.update(path)
    return sorted(cycles), sorted(orphans)
