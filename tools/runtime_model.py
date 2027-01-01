"""Shared V4 identifiers, lifecycle and pure Markdown primitives."""
from __future__ import annotations

import re
import stat
from datetime import datetime


class ValidationError(Exception):
    pass


class WriterBusy(ValidationError):
    """No operation started because another local writer still owns the lock."""


SAVE_SECTIONS = (
    "Metadata", "Player Characters", "Current Scenes", "Adventure Ledger", "Active Combat",
    "Active Quests", "Active World State", "DM Private State",
)
STAGES = (
    "new", "await-lore", "await-characters", "await-story",
    "await-final-settings", "playable", "playing", "between-adventures", "complete",
)
CHARACTER_ID = re.compile(r"pc-[a-z0-9](?:[a-z0-9-]{0,27}[a-z0-9])?")
ADVENTURE_ID = re.compile(r"[0-9]{4}")
CAMPAIGN_ID = re.compile(r"[0-9a-f]{32}")
DIGEST = re.compile(r"[0-9a-f]{64}")
MAX_TEXT_BYTES = 2 * 1024 * 1024
REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
FORMAT_VERSION = 4
RECENT_CONTEXT_MAX_CHARS = 4096


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValidationError(message)


def allowed_target(relative: str) -> bool:
    if relative in {"CAMPAIGN.md", "SAVE.md", "LORE.md", "CAMPAIGN_STORY.md"}:
        return True
    if relative.startswith("characters/") and relative.endswith(".md"):
        return CHARACTER_ID.fullmatch(relative[11:-3]) is not None
    return re.fullmatch(r"adventures/(?!0000)[0-9]{4}\.md", relative) is not None


def section_ranges(text: str, headings: tuple[str, ...], relative: str, level: int = 2) -> dict[str, tuple[int, int]]:
    """Use the same anchored markers for validation and editing. Inline # is prose."""
    matches = list(re.finditer(rf"(?m)^{'#' * level} ([^\n]+)\n", text + "\n"))
    require([m.group(1) for m in matches] == list(headings), f"Invalid section order: {relative}")
    return {key: (matches[i].end(), matches[i + 1].start() if i + 1 < len(matches) else len(text))
            for i, key in enumerate(headings)}


def section_bodies(text: str, headings: tuple[str, ...], relative: str, level: int = 2) -> dict[str, str]:
    bodies = {}
    for key, (start, end) in section_ranges(text, headings, relative, level).items():
        bodies[key] = text[start:end].strip()
        require(bodies[key] != "", f"Empty section {key}: {relative}")
    return bodies


def _sections(text: str, title: str, headings: tuple[str, ...], relative: str) -> dict[str, str]:
    require(text.startswith(f"# {title}\n"), f"Invalid title: {relative}")
    return section_bodies(text, headings, relative)


def field(text: str, key: str, relative: str) -> str:
    # Field names are literal, and only LF starts a new Markdown line.
    # Avoid compiling a separate regex per key on every CLI invocation.
    prefix = f"- {key}:"
    marker = "\n" + prefix
    first = text.startswith(prefix)
    count = int(first) + text.count(marker)
    require(count == 1, f"Field {key} occurs {count} times: {relative}")
    start = len(prefix) if first else text.index(marker) + len(marker)
    end = text.find("\n", start)
    value = text[start:end if end != -1 else None].strip()
    require(value != "" and len(value) <= 8192, f"Empty or oversized {key}: {relative}")
    return value


def canonical_number(value: str, key: str, relative: str, *, maximum: int = 2_147_483_647) -> int:
    require(re.fullmatch(r"0|[1-9][0-9]*", value) is not None, f"Invalid {key}: {relative}")
    require(len(value) <= len(str(maximum)), f"Excessive {key}: {relative}")
    number = int(value)
    require(number <= maximum, f"Excessive {key}: {relative}")
    return number


def timestamp(value: str, key: str, relative: str) -> None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValidationError(f"Invalid {key}: {relative}") from error
    require(parsed.tzinfo is not None, f"Timezone missing in {key}: {relative}")


def check_stage_step(before: str, after: str) -> None:
    next_stages = {
        "new": {"await-lore"},
        "await-lore": {"await-lore", "await-characters"},
        "await-characters": {"await-characters", "await-story"},
        "await-story": {"await-story", "await-final-settings"},
        "await-final-settings": {"await-final-settings", "playable"},
        "playable": {"playable", "playing"},
        "playing": {"playing", "between-adventures", "complete"},
        "between-adventures": {"between-adventures", "playable", "complete"},
        "complete": {"complete"},
    }
    if after not in next_stages.get(before, set()):
        raise ValidationError(f"Forbidden workflow stage transition: {before} -> {after}")


STATUS_ACTIONS = {"campaign-pause": ("active", "paused"), "campaign-resume": ("paused", "active")}


def pause_action(intent: dict, status: str, stage: str, has_rolls: bool) -> str | None:
    require(status != "ended", "Campaign has ended")
    ops = [entry["op"] for entry in intent["mutations"]]
    if any(op in STATUS_ACTIONS for op in ops):
        require(len(ops) == 1 and not has_rolls and
                not ({"mechanic", "new_items", "item_truths"} & intent.keys()),
                "Pause/resume requires a separate action without rolls")
        action = ops[0]
        require(stage in {"playing", "playable", "between-adventures"} and
                status == STATUS_ACTIONS[action][0], "Invalid pause/resume transition")
        return action
    require(status != "paused", "Campaign is paused; resume before gameplay")
    return None


def check_pause_transition(old: bytes, new: bytes, proposal: dict) -> None:
    """A legacy candidate or a recovery must obey the same one-action rule."""
    def split_save(data: bytes) -> tuple[str, str, str]:
        text = data.decode("utf-8")
        start, end = section_ranges(text, SAVE_SECTIONS, "SAVE.md")["Metadata"]
        return text[:start], text[start:end], text[end:]

    old_head, previous, old_body = split_save(old)
    new_head, current, new_body = split_save(new)
    pair = tuple(field(meta, "Campaign status", "SAVE.md") for meta in (previous, current))
    require(pair[0] != "ended", "Campaign has ended")
    if "paused" not in pair:
        return
    action = next((key for key, statuses in STATUS_ACTIONS.items() if pair == statuses), None)
    require(action is not None and proposal["targets"] == ["SAVE.md"] and not proposal["rolls"]
            and "mechanic" not in proposal, "Campaign is paused or pause/resume was combined with gameplay")
    require(field(current, "Last transition", "SAVE.md") == f"kind={action}", "Explicit pause/resume required")
    # The renderer normalizes separators on updated fields. Keep the rest of
    # the document byte-exact, including similarly named lines in scene text.
    allowed = r"(?m)^- (Campaign status|Save revision|Updated at|Last transition):.*$"
    require(old_head == new_head and old_body == new_body and
            re.sub(allowed, r"- \1:", previous) == re.sub(allowed, r"- \1:", current),
            "Pause/resume cannot modify gameplay")
