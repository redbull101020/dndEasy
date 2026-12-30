"""Check a candidate ZIP against the reviewed checkout and run isolated CLI journeys."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parents[1]
SCENARIOS = ("setup_check.py", "accept.py", "items_check.py", "lifecycle_check.py", "workshops_check.py",
             "alpha3_check.py")
PYTHON = [sys.executable, "-I", "-B", "-S", "-X", "utf8"]


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def reference() -> dict[str, str]:
    # Trust the reviewed development checkout, never a launcher supplied by the ZIP.
    verified = subprocess.run([*PYTHON, "trusted.py", "verify"], cwd=SOURCE, check=True,
                              stdout=subprocess.PIPE, timeout=60)
    manifest = (SOURCE / "TRUSTED.json").read_bytes()
    if json.loads(verified.stdout)["manifest"] != digest(manifest):
        raise ValueError("Checkout manifest changed after verification")
    # The two editable documents are deliberately outside the runtime manifest.
    return {
        **json.loads(manifest),
        "TRUSTED.json": digest(manifest),
        "trusted.py": digest((SOURCE / "trusted.py").read_bytes()),
        "CAMPAIGN.md": "e49bf6a2f9b15cfa7d479608293b4d85dc5ea0236aae83b930a9bd2c097a098b",
        "SAVE.md": "a80433d8b17d1e160473c5fdc7ab90b07f09a989083ea6479f19e8ab104db8f6",
    }


def unpack(path: Path, target: Path, pins: dict[str, str], sha256: str | None = None) -> str:
    if path.is_dir():
        candidates = list(path.glob("*.zip"))
        if len(candidates) != 1:
            raise ValueError("Expected exactly one ZIP in " + str(path))
        path = candidates[0]
    data = path.read_bytes()
    actual = digest(data)
    if sha256 is not None and sha256.lower() != actual:
        raise ValueError("Archive differs from the supplied SHA-256")
    sidecar = path.with_suffix(".sha256")
    if sha256 is None or sidecar.exists():
        if sidecar.read_text(encoding="ascii").strip() != f"{actual}  {path.name}":
            raise ValueError("Archive checksum file mismatch")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        # Match every entry, including order and duplicates, before creating files.
        if [entry.orig_filename for entry in archive.infolist()] != sorted(pins):
            raise ValueError("Unexpected ZIP contents")
        payloads = {}
        for name in pins:
            if archive.getinfo(name).file_size > 2 * 1024 * 1024:
                raise ValueError("Oversized member: " + name)
            payloads[name] = archive.read(name)
            if digest(payloads[name]) != pins[name]:
                raise ValueError("File differs from the checkout: " + name)
    target.mkdir()
    for name, payload in payloads.items():
        dest = target / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
    return actual


def check_pristine(root: Path, pins: dict[str, str]) -> None:
    actual = {p.relative_to(root).as_posix(): digest(p.read_bytes())
              for p in root.rglob("*") if p.is_file()}
    if actual != pins:
        raise ValueError("The unpacked template was modified during acceptance")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True, help="ZIP or directory with a single ZIP")
    parser.add_argument("--sha256", help="Optional independently obtained archive digest")
    parser.add_argument("--with-compatibility", action="store_true", help="Also restore V4.2.2 snapshots")
    args = parser.parse_args()
    pins = reference()
    with tempfile.TemporaryDirectory(prefix="dnd-accept-") as temporary:
        work = Path(temporary)
        pristine = work / "runtime"
        checksum = unpack(args.archive, pristine, pins, args.sha256)
        subprocess.run([*PYTHON, "trusted.py", "verify"], cwd=pristine, check=True, timeout=60)
        print("Verified ZIP", checksum, "Python", sys.version.split()[0], flush=True)
        for name in SCENARIOS:
            print("\n" + name, flush=True)
            shutil.copyfile(HERE / name, work / name)
            subprocess.run([*PYTHON, name], cwd=work, check=True, timeout=360)
            check_pristine(pristine, pins)
        print(f"\nPASS {len(SCENARIOS)} CLI scenarios, pristine template unchanged", flush=True)
        if args.with_compatibility:
            runner = HERE.parent / "compatibility" / "run.py"
            subprocess.run([*PYTHON, str(runner), "--template", str(pristine)],
                           cwd=work, check=True, timeout=360)
            check_pristine(pristine, pins)


if __name__ == "__main__":
    main()
