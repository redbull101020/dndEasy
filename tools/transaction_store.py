"""File boundaries, bounded readers and the on-disk transaction format."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from functools import wraps
from itertools import batched, islice
from pathlib import Path

from transaction_checks import (CHECK_TYPES, TX_ID, _baseline, _is_counter, _is_digest,
                                validate_rolls, validate_roll_record)
from runtime_model import (FORMAT_VERSION, MAX_TEXT_BYTES, REPARSE, STAGES, ValidationError,
                           WriterBusy, allowed_target)


JSON_LIMIT = 1024 * 1024
MANIFEST_LIMIT = 4 * JSON_LIMIT
ABORT_LIMIT = 64 * 1024
STATUS_LIMIT = 32
# Bound both the number of simultaneous file opens and queued work. Small
# campaigns and non-Windows filesystems keep the streaming, single-thread scan.
_STATUS_WORKERS = 4 if os.name == "nt" else 1
_STATUS_BATCH = 384
_STATUS_CHUNK = 48
_PARALLEL_THRESHOLD = 96
_READ_FLAGS = (os.O_RDONLY | getattr(os, "O_BINARY", 0) |
               getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
WRITER_TIMEOUT = 15.0
_writer = threading.local()
SERVICE_NAMES = frozenset({"status", "abort.json", "intent.json", "proposal.json", "manifest.json",
                           "render.json", "render-pending.json", "rolls.json"})


def digest(data: bytes | None) -> str | None:
    return hashlib.sha256(data).hexdigest() if data is not None else None


def _regular(info: os.stat_result) -> bool:
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
            not getattr(info, "st_file_attributes", 0) & REPARSE)


def _checked(root: Path, relative: str, *, directory: bool = False, missing: bool = True) -> Path:
    # Callers supply only exact schema names. Use lstat for every component,
    # including broken links/junctions, before touching a nested file.
    path = root
    parts = relative.split("/")
    for index, part in enumerate(parts):
        if not part or part in {".", ".."} or ":" in part or "\\" in part:
            raise ValidationError(f"Invalid transaction path: {relative}")
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            if not missing:
                raise ValidationError(f"Missing transaction path: {relative}") from None
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & REPARSE:
            raise ValidationError(f"Symlink or reparse point is forbidden: {relative}")
        if directory or index < len(parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                raise ValidationError(f"Expected a transaction directory: {relative}")
        elif not _regular(info):
            raise ValidationError(f"Expected an unlinked regular file: {relative}")
    return path


def _try_lock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt
        # Windows byte-range locks also exclude readers. Reserve one byte
        # beyond the largest valid document on an immutable, read-only handle.
        os.lseek(fd, MAX_TEXT_BYTES + 1, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def writer_lock(root: Path) -> Iterator[None]:
    """Hold one OS lock per installed campaign through the entire operation.

    AGENTS.md is required, fingerprinted and never replaced by a transaction.
    Closing the handle (including on process exit) releases the lock. A nested
    render/prepare/apply in the owning thread keeps the outer handle open.
    """
    key = (os.getpid(), root.absolute())
    previous = getattr(_writer, "owner", None)
    if previous == key:
        yield
        return
    path = _checked(root, "AGENTS.md", missing=False)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb", buffering=0) as handle:
        fd = handle.fileno()
        deadline = time.monotonic() + WRITER_TIMEOUT
        while True:
            try:
                _try_lock(fd)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise WriterBusy("Campaign writer busy; retry the same request") from exc
                time.sleep(0.05)
        info = os.fstat(fd)
        if not _regular(info) or not os.path.samestat(info, path.lstat()):
            raise ValidationError("Campaign lock file changed")
        _writer.owner = key
        try:
            yield
        finally:
            _writer.owner = previous


def serialized_writer(operation):
    @wraps(operation)
    def locked(root: Path, *args, **kwargs):
        with writer_lock(root):
            return operation(root, *args, **kwargs)
    return locked


def transaction_folder(root: Path, identifier: str, *, missing: bool = False) -> Path:
    if not isinstance(identifier, str) or TX_ID.fullmatch(identifier) is None:
        raise ValidationError("Transaction ID must contain exactly eight digits")
    return _checked(root, f"transactions/{identifier}", directory=True, missing=missing)


def tx_path(root: Path, folder: Path, relative: str) -> Path:
    if TX_ID.fullmatch(folder.name) is None or folder != root / "transactions" / folder.name:
        raise ValidationError("Transaction folder does not belong to this project")
    name = relative.removesuffix(".tmp-v4")
    if (name not in SERVICE_NAMES and not re.fullmatch(r"roll-(?:0[1-9]|1[0-9]|2[0-4])\.json", name)
            and not (name.startswith(("new/", "old/")) and allowed_target(name[4:]))):
        raise ValidationError(f"Unexpected transaction member: {relative}")
    return _checked(root, f"transactions/{folder.name}/{relative}")


def canonical_path(root: Path, relative: str) -> Path:
    if not allowed_target(relative):
        raise ValidationError("Forbidden transaction target")
    return _checked(root, relative)


def draft_temporary(root: Path, folder: Path) -> str | None:
    """Find one interrupted draft write without traversing links or arbitrary directories."""
    directories = {"new", "old", "new/characters", "old/characters", "new/adventures", "old/adventures"}
    pending = None
    todo = [folder]
    while todo:
        for entry in todo.pop().iterdir():
            name = entry.relative_to(folder).as_posix()
            if name in directories:
                todo.append(_checked(root, f"transactions/{folder.name}/{name}", directory=True, missing=False))
                continue
            tx_path(root, folder, name)
            # Cancellation itself can be resumed independently of the draft write.
            if name.endswith(".tmp-v4") and name not in {"abort.json.tmp-v4", "status.tmp-v4"}:
                if pending is not None:
                    raise ValidationError("Conflicting temporary transaction files")
                pending = name.removesuffix(".tmp-v4")
    return pending


def read_bounded(path: Path | str, limit: int = MAX_TEXT_BYTES) -> bytes:
    """Read the original size, allowing at most one extra byte to detect growth."""
    info = os.lstat(path)
    if not _regular(info) or not 0 < info.st_size <= limit:
        raise ValidationError(f"Missing, linked, empty or oversized file: {os.path.basename(path)}")
    size = info.st_size
    fd = os.open(path, _READ_FLAGS)
    try:
        current = os.fstat(fd)
        if not _regular(current) or not os.path.samestat(info, current) or current.st_size != size:
            raise ValidationError(f"File changed before reading: {os.path.basename(path)}")
        # Keep the common case to one read. Only an empty read means EOF.
        data = os.read(fd, size + 1)
        if data and len(data) < size:
            data = bytearray(data)
            while len(data) < size:
                chunk = os.read(fd, min(size + 1 - len(data), 1024 * 1024))
                if not chunk:
                    break
                data.extend(chunk)
            data = bytes(data)
        # The file can grow or shrink after the kernel has copied the bytes.
        final = os.fstat(fd)
        if len(data) != size or final.st_size != size or not _regular(final):
            raise ValidationError(f"File changed while reading: {os.path.basename(path)}")
        return data
    finally:
        os.close(fd)


def read_existing(root: Path, relative: str) -> bytes | None:
    if relative.startswith("transactions/"):
        _, identifier, member = relative.split("/", 2)
        path = tx_path(root, root / "transactions" / identifier, member)
        limit = JSON_LIMIT if member.endswith(".json") else MAX_TEXT_BYTES
    else:
        path, limit = canonical_path(root, relative), MAX_TEXT_BYTES
    return read_bounded(path, limit) if path.exists() else None


def load_json(raw: bytes, label: str) -> dict:
    def unique(pairs: list[tuple[str, object]]) -> dict:
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValidationError(f"Duplicate JSON field: {label}")
        return obj

    def reject_number(_value: str) -> None:
        raise ValidationError(f"Expected finite integer JSON numbers: {label}")

    def check_depth(value: object, depth: int) -> None:
        if depth > 64:
            raise ValidationError(f"Excessive JSON nesting: {label}")
        if isinstance(value, dict):
            for key, child in value.items():
                key.encode("utf-8")
                check_depth(child, depth + 1)
        elif isinstance(value, list):
            for child in value:
                check_depth(child, depth + 1)
        elif isinstance(value, str):
            value.encode("utf-8")

    try:
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                         parse_float=reject_number, parse_constant=reject_number)
        check_depth(obj, 0)
    except (ValueError, RecursionError) as exc:
        raise ValidationError(f"Invalid JSON: {label}") from exc
    if not isinstance(obj, dict):
        raise ValidationError(f"Expected JSON object: {label}")
    return obj


def read_json(path: Path, limit: int = JSON_LIMIT) -> dict:
    return load_json(read_bounded(path, limit), path.name)


def _parse_status(raw: bytes, identifier: str) -> str:
    value = raw.strip()
    if value not in {b"rolled", b"preparing", b"prepared", b"committed", b"aborted"}:
        raise ValidationError(f"Invalid transaction status: {identifier}")
    return value.decode("ascii")


def read_status(root: Path, folder: Path) -> str | None:
    path = tx_path(root, folder, "status")
    if not path.exists():
        return None
    return _parse_status(read_bounded(path, STATUS_LIMIT), folder.name)


def operation_status(root: Path, folder: Path) -> str | None:
    """Only abort may proceed once its cancellation record has been started."""
    status = read_status(root, folder)
    if status != "aborted" and any(tx_path(root, folder, name).exists()
                                   for name in ("abort.json", "abort.json.tmp-v4")):
        raise ValidationError("Interrupted cancellation; retry abort with the original reason")
    return status


def _scan_status(folder: os.DirEntry[str]) -> tuple[str, str | None]:
    # Never rely on cached DirEntry attributes. read_bounded checks the final
    # component separately and verifies the opened file's identity with fstat.
    info = os.lstat(folder.path)
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & REPARSE:
        raise ValidationError(f"Symlink or reparse point is forbidden: {folder.name}")
    if not stat.S_ISDIR(info.st_mode):
        raise ValidationError(f"Expected a transaction directory: {folder.name}")
    try:
        raw = read_bounded(folder.path + os.sep + "status", STATUS_LIMIT)
    except FileNotFoundError:
        return folder.path, None
    status = _parse_status(raw, folder.name)
    if status == "aborted":
        try:
            record = read_json(Path(folder.path) / "abort.json", ABORT_LIMIT)
        except FileNotFoundError:
            raise ValidationError(f"Aborted transaction has no reason: {folder.name}") from None
        if (set(record) != {"reason", "rolls"} or not isinstance(record["reason"], str) or
                not record["reason"].strip() or len(record["reason"]) > 1000):
            raise ValidationError(f"Invalid abort record: {folder.name}")
        validate_rolls(record["rolls"])
    return folder.path, status


def _scan_chunk(folders: tuple[os.DirEntry[str], ...]) -> list[tuple[str, str | None]]:
    return list(map(_scan_status, folders))


def _iter_status_paths(root: Path) -> Iterator[tuple[str, str | None]]:
    """Read fresh statuses at every boundary, overlapping only independent I/O."""
    directory = _checked(root, "transactions", directory=True, missing=False)
    with os.scandir(directory) as entries:
        folders = (entry for entry in entries if TX_ID.fullmatch(entry.name))
        if _STATUS_WORKERS == 1:
            yield from map(_scan_status, folders)
            return
        batch = list(islice(folders, _STATUS_BATCH))
        if len(batch) < _PARALLEL_THRESHOLD:
            yield from map(_scan_status, batch)
            return
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=_STATUS_WORKERS) as pool:
            while batch:
                # Amortize scheduling across small groups of adjacent reads.
                # map preserves directory order and propagates reader failures.
                for results in pool.map(_scan_chunk, batched(batch, _STATUS_CHUNK)):
                    yield from results
                batch = list(islice(folders, _STATUS_BATCH))


def iter_transaction_statuses(root: Path) -> Iterator[tuple[Path, str | None]]:
    for folder, status in _iter_status_paths(root):
        yield Path(folder), status


def unfinished_transaction(root: Path, current: Path | None = None) -> str | None:
    # Most entries are committed. Only materialize paths for possible blockers.
    for folder, status in _iter_status_paths(root):
        if status not in {"committed", "aborted"}:
            other = Path(folder)
            if other != current:
                return other.name
    return None


def pending_write(path: Path, data: bytes) -> bool:
    """Only resume the exact regular file expected from this transaction."""
    temp = path.with_name(path.name + ".tmp-v4")
    try:
        info = temp.lstat()
    except FileNotFoundError:
        return False
    if not _regular(info) or info.st_size != len(data) or read_bounded(temp, len(data)) != data:
        raise ValidationError(f"Unexpected temporary file; preserved for inspection: {temp}")
    return True


def write_durable(path: Path, data: bytes, *, resume: bool = False) -> None:
    """Write an already checked canonical_path or tx_path via a sibling file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp-v4")
    if pending_write(path, data):
        if not resume:
            raise ValidationError(f"Temporary file already exists; preserved for inspection: {temp}")
        with temp.open("r+b") as stream:
            os.fsync(stream.fileno())
    else:
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    os.replace(temp, path)


def write_abort(root: Path, folder: Path, record: dict) -> None:
    """Publish cancellation in order. Never replace a previously chosen reason."""
    path = tx_path(root, folder, "abort.json")
    status = tx_path(root, folder, "status")
    data = (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    if len(data) > ABORT_LIMIT:
        raise ValidationError("Oversized abort record")
    # A status temp can only belong to this cancellation after the record was
    # published. Reject conflicts before writing even the first file.
    pending_status = pending_write(status, b"aborted\n")
    pending_record = pending_write(path, data)
    if path.exists():
        if pending_record or read_bounded(path, ABORT_LIMIT) != data:
            raise ValidationError("Abort record conflicts with the original cancellation")
    elif pending_status:
        raise ValidationError("Pending abort status has no published cancellation record")
    else:
        write_durable(path, data, resume=True)
    write_durable(status, b"aborted\n", resume=True)


def load_proposal(root: Path, folder: Path) -> dict:
    proposal = read_json(tx_path(root, folder, "proposal.json"))
    validate_proposal(proposal)
    return proposal


def validate_proposal(proposal: dict) -> None:
    required = {"expected_configuration_revision", "expected_save_revision", "targets", "rolls", "reason"}
    if not isinstance(proposal, dict) or not required <= set(proposal) or set(proposal) - required - {"mechanic"}:
        raise ValidationError("Invalid proposal shape")
    if not _is_counter(proposal["expected_configuration_revision"]) or not _is_counter(proposal["expected_save_revision"]):
        raise ValidationError("Expected revisions must be integers")
    if not isinstance(proposal["targets"], list) or not proposal["targets"] or len(proposal["targets"]) > 24:
        raise ValidationError("Invalid target list")
    if not isinstance(proposal["reason"], str) or not 1 <= len(proposal["reason"]) <= 1000:
        raise ValidationError("Missing transaction reason")
    validate_rolls(proposal["rolls"])
    from protocol import PROPOSAL, validate_node
    validate_node(proposal, PROPOSAL, "proposal")
    target_list(proposal)


def target_list(proposal: dict) -> list[str]:
    targets = proposal["targets"]
    if any(not isinstance(item, str) or not allowed_target(item) for item in targets):
        raise ValidationError("Forbidden transaction target")
    if len(targets) != len(set(targets)) or "SAVE.md" not in targets:
        raise ValidationError("SAVE.md is mandatory and targets must be unique")
    return sorted(targets, key=lambda item: item != "SAVE.md")


def _validate_candidate(candidate: dict, proposal: dict) -> None:
    counts = {"configuration_revision", "save_revision", "completed_adventures", "character_count",
              "item_truth_count", "item_effect_event_count"}
    fields = {"status", "scope", "format_version", "campaign_id", "workflow_stage", "configuration_status",
              "campaign_status", "active_adventure", "adventure_candidate", "local_reference_hashes_verified",
              "operational_fingerprints_verified"}
    if set(candidate) != fields | counts or any(not _is_counter(candidate[k]) for k in counts):
        raise ValidationError("Invalid prepared candidate fields")
    if (candidate["status"] != "PASS" or candidate["scope"] not in ("turn", "full") or
            candidate["format_version"] != FORMAT_VERSION or candidate["workflow_stage"] not in STAGES or
            candidate["configuration_status"] not in ("setup-required", "ready") or
            candidate["campaign_status"] not in ("setup-required", "active", "paused", "ended") or
            candidate["local_reference_hashes_verified"] is not (candidate["scope"] == "full") or
            candidate["operational_fingerprints_verified"] is not True or
            not isinstance(candidate["campaign_id"], str) or not re.fullmatch(r"[0-9a-f]{32}", candidate["campaign_id"])):
        raise ValidationError("Invalid prepared candidate status")
    if (candidate["save_revision"] != proposal["expected_save_revision"] + 1 or
            candidate["configuration_revision"] != proposal["expected_configuration_revision"] +
            int("CAMPAIGN.md" in proposal["targets"])):
        raise ValidationError("Invalid prepared candidate revisions")
    for field_name in ("active_adventure", "adventure_candidate"):
        value = candidate[field_name]
        if not isinstance(value, str) or not re.fullmatch(r"none|(?!0000)[0-9]{4}", value):
            raise ValidationError("Invalid prepared adventure ID")


def prepared_manifest(root: Path, folder: Path, *, pending: bool = False) -> dict:
    name = "manifest.json.tmp-v4" if pending else "manifest.json"
    manifest = read_json(tx_path(root, folder, name), MANIFEST_LIMIT)
    mandatory = {"proposal", "files", "candidate", "baseline", "roll_sha256"}
    if (set(manifest) not in (mandatory, mandatory | {"intent_sha256"}) or
            not all(isinstance(manifest[name], dict) for name in ("proposal", "files", "candidate")) or
            not _baseline(manifest["baseline"]) or
            any(manifest.get(key) is not None and not _is_digest(manifest[key])
                for key in ("intent_sha256", "roll_sha256"))):
        raise ValidationError("Invalid prepared manifest")
    proposal = manifest["proposal"]
    validate_proposal(proposal)
    _validate_candidate(manifest["candidate"], proposal)
    if (bool(proposal["rolls"]) != bool(manifest["roll_sha256"]) or
            set(manifest["files"]) != set(proposal["targets"])):
        raise ValidationError("Prepared manifest roll or target mismatch")
    for target, pair in manifest["files"].items():
        if (not isinstance(pair, dict) or set(pair) != {"old", "new"} or not _is_digest(pair["new"]) or
                (pair["old"] is not None and not _is_digest(pair["old"])) or pair["old"] == pair["new"] or
                (target in manifest["baseline"] and pair["old"] != manifest["baseline"][target])):
            raise ValidationError(f"Invalid prepared file receipt: {target}")
    return manifest
