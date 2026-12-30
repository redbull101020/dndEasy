"""Build the deterministic final V4 archive from an explicit allowlist."""

from __future__ import annotations

if __name__ == "__main__":
    # Compatibility entry. The supported command starts trusted.py directly.
    import subprocess
    import sys
    from pathlib import Path
    raise SystemExit(subprocess.call([sys.executable, "-I", "-B", "-S", "-X", "utf8",
                                    str(Path(__file__).resolve().parents[1] / "trusted.py"),
                                    "build_release", *sys.argv[1:]]))

import hashlib
import os
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path

from transaction_store import read_bounded
from v4_core import _safe_path, validate


ARCHIVE_NAME = "GPT-DND-Runtime-v4.3.0-alpha.3-2026-12-30.zip"
CHECKSUM_NAME = ARCHIVE_NAME.removesuffix(".zip") + ".sha256"
ZIP_TIMESTAMP = (2026, 12, 30, 0, 0, 0)

# These two documents are mutable in a campaign. Pin only the distribution
# templates here, independently of the state validation used during play.
TEMPLATE_SHA256 = {
    "CAMPAIGN.md": "e49bf6a2f9b15cfa7d479608293b4d85dc5ea0236aae83b930a9bd2c097a098b",
    "SAVE.md": "a80433d8b17d1e160473c5fdc7ab90b07f09a989083ea6479f19e8ab104db8f6",
}

ROOT_FILES = (
    "ACCEPTANCE_TEST.md",
    "AGENTS.md",
    "BACKUP_CONTRACT.md",
    "CAMPAIGN_CONTRACT.md",
    "CAMPAIGN.md",
    "CHATGPT_DESKTOP_TEST_GUIDE.md",
    "JOURNAL_CONTRACT.md",
    "PROJECT_INSTRUCTIONS.md",
    "README.md",
    "SAVE_CONTRACT.md",
    "SAVE.md",
    "SECURITY.md",
    "SETUP_GUIDE.md",
    "TOKEN_METRICS.md",
    "SNAPSHOTS.md",
    "trusted.py",
    "TRUSTED.json",
    "schemas/runtime-v1.schema.json",
)
RUNTIME_READMES = tuple(f"{name}/README.md" for name in (
    "adventures", "backups", "characters", "journal", "references", "transactions",
))
WORKSHOP_FILES = tuple(f"workshops/{name}" for name in (
    "ADVENTURE_TEMPLATE.md",
    "CHARACTER_GUIDE.md",
    "CHARACTER_TEMPLATE.md",
    "COORDINATOR_GUIDE.md",
    "LORE_GUIDE.md",
    "LORE_TEMPLATE.md",
    "NARRATIVE_GUIDE.md",
    "STORY_TEMPLATE.md",
))
TOOL_FILES = tuple(f"tools/{name}" for name in (
    "README.md",
    "build_release.py",
    "cli_errors.py",
    "protocol.py",
    "runtime_model.py",
    "snapshot.py",
    "transaction_checks.py",
    "transaction_rules.py",
    "transaction_store.py",
    "test_v42_context.py",
    "test_v42_performance.py",
    "test_v42_protocol.py",
    "test_v42_render.py",
    "test_v42_snapshot.py",
    "test_v42_store.py",
    "test_v42_trust.py",
    "test_v421_boundary.py",
    "test_v421_commit.py",
    "test_v421_context.py",
    "test_v421_mechanics.py",
    "test_v422_commit.py",
    "test_v422_context.py",
    "test_v422_mechanics.py",
    "test_v422_runtime.py",
    "test_v43_writers.py",
    "test_v43_drafts.py",
    "test_v43_recovery.py",
    "test_v43_snapshot.py",
    "test_v432_workshops.py",
    "test_v432_character.py",
    "test_v432_performance.py",
    "test_v433_level_up.py",
    "test_v433_diagnostics.py",
    "diagnostics.py",
    "level_up.py",
    "workshop_character.py",
    "workshop_render.py",
    "dice.py",
    "state_commit.py",
    "state_render.py",
    "test_dice.py",
    "test_release.py",
    "test_state_render.py",
    "test_token_metrics.py",
    "test_turn_context.py",
    "test_v41_commit.py",
    "test_v41_context.py",
    "test_v41_mechanics.py",
    "test_v41_rolls.py",
    "test_validate_runtime.py",
    "turn_context.py",
    "v4_core.py",
    "validate_runtime.py",
))
PACKAGE_FILES = tuple(sorted(ROOT_FILES + RUNTIME_READMES + WORKSHOP_FILES + TOOL_FILES))


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def reset_inherited_permissions(path: Path, *, platform: str = os.name) -> None:
    if platform != "nt":
        return
    completed = subprocess.run(
        ["icacls", str(path), "/reset", "/Q"],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise RuntimeError(f"Could not restore inherited Windows permissions for {path}: {detail}")


def audit_sources(root: Path) -> dict[str, bytes]:
    distribution = Path(__file__).resolve().parents[1]
    reviewed = {}
    expected = set(PACKAGE_FILES)
    if len(expected) != len(PACKAGE_FILES):
        raise RuntimeError("Release allowlist contains duplicates")
    for relative in PACKAGE_FILES:
        path = _safe_path(root, relative)
        if not path.is_file() or path.is_symlink():
            raise RuntimeError(f"Missing or unsafe release file: {relative}")
        resolved = path.resolve(strict=True)
        if root != resolved and root not in resolved.parents:
            raise RuntimeError(f"Release file escapes root: {relative}")
        data = read_bounded(path)
        if b"\r" in data or data.startswith(b"\xef\xbb\xbf"):
            raise RuntimeError(f"Release files require UTF-8 without BOM and LF: {relative}")
        text = data.decode("utf-8")
        if relative in TEMPLATE_SHA256:
            if hashlib.sha256(data).hexdigest() != TEMPLATE_SHA256[relative]:
                raise RuntimeError(f"Modified campaign template cannot be distributed: {relative}")
        elif root != distribution and data != read_bounded(_safe_path(distribution, relative)):
            raise RuntimeError(f"Source differs from the verified distribution: {relative}")
        reviewed[relative] = data
        for forbidden in ("v" + "3_core", ".tmp-v" + "3", "RuntimeV" + "3", "Format version: " + "3"):
            if forbidden in text:
                raise RuntimeError(f"Stale implementation token in {relative}: {forbidden}")
        for line_number, line in enumerate(text.splitlines(), 1):
            if re.search(r"(?i)\bv3\b", line) is None:
                continue
            allowed_context = ("мигр", "ранн", "reject", "without_migration", "test_v3_documents")
            if not any(token in line.lower() for token in allowed_context):
                raise RuntimeError(f"Unexplained previous-version reference in {relative}:{line_number}")
    for directory in ("adventures", "backups", "characters", "journal", "transactions"):
        entries = {path.name for path in (root / directory).iterdir() if path.name != "__pycache__"}
        if entries != {"README.md"}:
            raise RuntimeError(f"Generated runtime state is present in {directory}/")
    return reviewed


def write_archive(reviewed: dict[str, bytes], target: Path) -> None:
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for relative in PACKAGE_FILES:
            info = zipfile.ZipInfo(relative, ZIP_TIMESTAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, reviewed[relative], compresslevel=9)


def verify_archive(path: Path) -> None:
    with zipfile.ZipFile(path, "r") as archive:
        names = archive.namelist()
        if names != list(PACKAGE_FILES):
            raise RuntimeError("Release archive entries differ from the allowlist")
        if archive.testzip() is not None:
            raise RuntimeError("Release archive failed CRC verification")


def create_release(root: Path, output_dir: Path) -> tuple[Path, Path]:
    root = root.resolve(strict=True)
    state = validate(root)
    if state["status"] != "PASS" or state["workflow_stage"] != "new":
        raise RuntimeError("A validated, pristine template is required")
    reviewed = audit_sources(root)
    output_dir.mkdir(parents=True, exist_ok=True)
    archive_target = output_dir / ARCHIVE_NAME
    checksum_target = output_dir / CHECKSUM_NAME
    if archive_target.exists() or checksum_target.exists():
        raise RuntimeError("Final release target already exists")
    with tempfile.TemporaryDirectory(prefix=".v4-release-", dir=output_dir) as temporary:
        temporary_dir = Path(temporary)
        archive_temp = temporary_dir / ARCHIVE_NAME
        checksum_temp = temporary_dir / CHECKSUM_NAME
        write_archive(reviewed, archive_temp)
        verify_archive(archive_temp)
        digest = sha256(archive_temp)
        checksum_temp.write_text(f"{digest}  {ARCHIVE_NAME}\n", encoding="ascii", newline="\n")
        installed: list[Path] = []
        try:
            os.replace(checksum_temp, checksum_target)
            installed.append(checksum_target)
            os.replace(archive_temp, archive_target)
            installed.append(archive_target)
            for path in installed:
                reset_inherited_permissions(path)
        except Exception:
            for path in installed:
                path.unlink(missing_ok=True)
            raise
    return archive_target, checksum_target


def main() -> int:
    from cli_errors import Parser
    parser = Parser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--output-dir", type=Path)
    arguments = parser.parse_args()
    output = arguments.output_dir or arguments.root / "release"
    archive, checksum = create_release(arguments.root, output)
    print(f"archive={archive}")
    print(f"sha256={sha256(archive)}")
    print(f"checksum={checksum}")
    return 0
