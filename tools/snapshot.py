"""Create a data-only external snapshot, or restore it from a clean trusted runtime."""

from __future__ import annotations

if __name__ == "__main__":
    # Compatibility entry. The supported command starts trusted.py directly.
    import subprocess
    import sys
    from pathlib import Path
    raise SystemExit(subprocess.call([sys.executable, "-I", "-B", "-S", "-X", "utf8",
                                    str(Path(__file__).resolve().parents[1] / "trusted.py"),
                                    "snapshot", *sys.argv[1:]]))

from cli_errors import Parser, failure
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from build_release import PACKAGE_FILES
from state_commit import ConfigurationHistory, _verified_cancellation, _verify_prepared_package
from transaction_rules import check_receipt_save
from transaction_store import (MANIFEST_LIMIT, iter_transaction_statuses, operation_status,
                               prepared_manifest, read_bounded, read_json, tx_path, writer_lock)
from turn_context import assert_bootstrap_available, campaign_sections
from v4_core import BASE_DIRS, ValidationError, _safe_path, allowed_target, field, require, validate


INDEX = "SNAPSHOT.json"
INDEX_LIMIT = 32 * 1024 * 1024
ROOT_DATA = {"CAMPAIGN.md", "SAVE.md", "LORE.md", "CAMPAIGN_STORY.md"}
DATA_DIRS = {"adventures", "characters", "journal", "transactions"}
ROOT_NAMES = {name.casefold(): name for name in ROOT_DATA | DATA_DIRS}
TX_DIRECTORY = re.compile(r"transactions/[0-9]{8}(?:/(?:new|old)(?:/(?:adventures|characters))?)?")


def _directory(path: Path) -> Path:
    absolute = path.absolute()
    require(absolute.parent != absolute, "A project or snapshot directory is required")
    _safe_path(Path(absolute.anchor), "/".join(absolute.parts[1:]), directory=True)
    return absolute.resolve(strict=True)


def _external(destination: Path, *sources: Path) -> Path:
    require(destination.name and destination.name not in {".", ".."}, "A new directory name is required")
    parent = _directory(destination.parent)
    target = _safe_path(parent, destination.name, directory=True, allow_missing=True)
    require(not target.exists(), "Snapshot destination must be a new directory")
    require(all(source not in target.parents for source in sources), "Destination must be external")
    return target


def _put(root: Path, relative: str, data: bytes) -> None:
    target = _safe_path(root, relative, allow_missing=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _files(root: Path, *, snapshot: bool, directory: str = ""):
    """Enumerate from the filesystem using a fixed grammar, never using paths from the index."""
    for entry in (root / directory).iterdir():
        name = entry.relative_to(root).as_posix()
        if not directory:
            # Fixed-path validation can succeed with different casing on Windows.
            # Reject such entries instead of silently omitting them from both scans.
            canonical = ROOT_NAMES.get(name.casefold())
            if canonical is None:
                if name == INDEX and snapshot:
                    continue
                require(not snapshot and not name.endswith(".tmp-v4"), f"Unexpected snapshot entry: {name}")
                continue
            require(name == canonical, f"Incorrect campaign path case: {name}, expected {canonical}")
        if name in DATA_DIRS or TX_DIRECTORY.fullmatch(name):
            _safe_path(root, name, directory=True)
            yield from _files(root, snapshot=snapshot, directory=name)
            continue
        path = _safe_path(root, name)
        if not snapshot and directory in DATA_DIRS and entry.name == "README.md":
            continue
        if name.startswith("transactions/"):
            require(directory != "transactions", f"Unexpected transaction entry: {name}")
            _, identifier, member = name.split("/", 2)
            folder = root / "transactions" / identifier
            tx_path(root, folder, member)
            if member.endswith(".tmp-v4") or (member == "intent.json" and path.lstat().st_size == 0):
                # Leave unpublished evidence at the source. _inventory verifies
                # the entire cancellation before accepting the remaining files.
                require(not snapshot and operation_status(root, folder) == "aborted",
                        f"Unexpected transaction entry: {name}")
                continue
        else:
            require(allowed_target(name) or re.fullmatch(r"journal/[0-9]+\.md", name),
                    f"Unexpected campaign data: {name}")
        yield name, path


def _inventory(root: Path, *, snapshot: bool, copy_to: Path | None = None,
               state: dict | None = None) -> dict[str, str]:
    hashes = {}
    for name, path in _files(root, snapshot=snapshot):
        raw = read_bounded(path, MANIFEST_LIMIT)
        hashes[name] = hashlib.sha256(raw).hexdigest()
        if copy_to is not None:
            _put(copy_to, name, raw)
    require({"CAMPAIGN.md", "SAVE.md"} <= hashes.keys(), "Missing campaign or save in snapshot")
    history = {}
    configurations = ConfigurationHistory(root)
    for folder, status in iter_transaction_statuses(root):
        require(status in {"committed", "aborted"} and operation_status(root, folder) == status,
                f"Unfinished transaction: {folder.name}")
        if status == "committed":
            receipt = prepared_manifest(root, folder)
            prefix = f"transactions/{folder.name}/"
            if state is not None:
                # Compare historical receipts with the validated campaign, never with
                # an untrusted index. Earlier commits remain replayable after upgrades.
                candidate = receipt["candidate"]
                require(candidate["campaign_id"] == state["campaign_id"] and
                        candidate["save_revision"] <= state["save_revision"] and
                        candidate["configuration_revision"] <= state["configuration_revision"],
                        f"Invalid transaction receipt: {folder.name}")
                revision = candidate["save_revision"]
                require(revision not in history, f"Duplicate committed save revision: {revision}")
                check_receipt_save(root, folder, receipt)
                history[revision] = receipt["files"]["SAVE.md"]
            # Legacy proposals have neither an intent nor its digest.
            require(hashes.get(prefix + "intent.json") == receipt.get("intent_sha256"),
                    f"Changed transaction intent: {folder.name}")
            for target, versions in receipt["files"].items():
                for version, expected in versions.items():
                    require(hashes.get(prefix + version + "/" + target) == expected,
                            f"Changed transaction copy: {folder.name}/{version}/{target}")
            _verify_prepared_package(root, folder, receipt)
            configurations.check(receipt, committed=True)
        else:
            _verified_cancellation(root, folder, configurations)
    if state is not None:
        # A legacy history may start late or have gaps. Compare only known neighbours.
        for revision, pair in history.items():
            if revision - 1 in history:
                require(history[revision - 1]["new"] == pair["old"],
                        f"Inconsistent transaction history at save revision: {revision}")
            if revision == state["save_revision"]:
                require(pair["new"] == hashes["SAVE.md"], "Latest transaction differs from SAVE.md")
    return hashes


def _state(root: Path) -> dict:
    result = validate(root)
    require(result["status"] == "PASS" and result["scope"] == "full", "Full validation required")
    assert_bootstrap_available(root, result, {})
    return {key: result[key] for key in ("campaign_id", "configuration_revision", "save_revision", "workflow_stage")}


def _verify(root: Path, state: dict, hashes: dict) -> None:
    index = read_json(_safe_path(root, INDEX), INDEX_LIMIT)
    require(index == {"format": "campaign-snapshot-1", "state": state, "sha256": hashes} and
            all(type(index["state"][key]) is int for key in ("save_revision", "configuration_revision")),
            "Snapshot index, hashes or revisions do not match")


def _publish(stage: Path, destination: Path, state: dict, count: int) -> dict:
    require(not destination.exists() and not destination.is_symlink(), "Destination already exists")
    stage.rename(destination)
    return {"status": "PASS", "destination": str(destination), "files": count, **state}


def create_snapshot(root: Path, destination: Path) -> dict:
    root = _directory(root)
    with writer_lock(root):
        return _create_snapshot(root, destination)


def _create_snapshot(root: Path, destination: Path) -> dict:
    destination = _external(destination, root)
    state = _state(root)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".campaign-") as temp:
        stage = Path(temp) / "snapshot"
        stage.mkdir()
        for directory in DATA_DIRS:
            (stage / directory).mkdir()
        hashes = _inventory(root, snapshot=False, copy_to=stage, state=state)
        index = {"format": "campaign-snapshot-1", "state": state, "sha256": hashes}
        encoded = json.dumps(index, sort_keys=True, ensure_ascii=False).encode("utf-8")
        require(len(encoded) <= INDEX_LIMIT, "Snapshot index exceeds 32 MiB")
        _put(stage, INDEX, encoded)
        _verify(stage, state, _inventory(stage, snapshot=True))
        require(hashes == _inventory(root, snapshot=False) and state == _state(root),
                "Campaign changed during snapshot")
        return _publish(stage, destination, state, len(hashes))


def restore_snapshot(template: Path, snapshot: Path, destination: Path) -> dict:
    template, snapshot = _directory(template), _directory(snapshot)
    require(template != snapshot and template not in snapshot.parents and snapshot not in template.parents,
            "Snapshot and template must be separate")
    destination = _external(destination, template, snapshot)
    require(_state(template)["workflow_stage"] == "new" and
            set(_inventory(template, snapshot=False)) == {"CAMPAIGN.md", "SAVE.md"}, "Clean template required")
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".campaign-") as temp:
        stage = Path(temp) / "restore"
        stage.mkdir()
        for directory in BASE_DIRS:
            (stage / directory).mkdir()
        # No script, guide, executable or template can come from snapshot payload.
        for relative in PACKAGE_FILES:
            if relative not in ROOT_DATA:
                _put(stage, relative, read_bounded(_safe_path(template, relative), MANIFEST_LIMIT))
        hashes = _inventory(snapshot, snapshot=True, copy_to=stage)
        access = field(campaign_sections(stage, {})["Rules Baseline"], "Baseline reference access", "CAMPAIGN.md")
        if access.startswith("local: references/"):
            relative = access.removeprefix("local: ")
            if relative != "references/README.md":
                _put(stage, relative, read_bounded(_safe_path(template, relative), 256 * 1024 * 1024))
        state = _state(stage)
        _verify(snapshot, state, hashes)
        require(hashes == _inventory(stage, snapshot=False, state=state) == _inventory(snapshot, snapshot=True),
                "Snapshot changed during restore")
        return _publish(stage, destination, state, len(hashes))


def main() -> int:
    parser = Parser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    commands.add_parser("create").add_argument("destination", type=Path)
    restore = commands.add_parser("restore")
    restore.add_argument("snapshot", type=Path)
    restore.add_argument("destination", type=Path)
    args = parser.parse_args()
    root = Path(__file__).absolute().parent.parent
    try:
        if args.operation == "create":
            result = create_snapshot(root, args.destination)
        else:
            result = restore_snapshot(root, args.snapshot, args.destination)
    except (ValidationError, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError,
            OverflowError, RecursionError) as error:
        return failure(error, operation="snapshot")
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return 0
