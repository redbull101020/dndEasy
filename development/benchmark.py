"""One process, synthetic temporary fixtures, no changes to source or real campaigns."""
import json
import platform
import statistics
import sys
from pathlib import Path
from time import perf_counter, perf_counter_ns

base = Path(__file__).resolve().parent
root = base.parent
sys.path.insert(0, str(root / "tools"))
import test_validate_runtime as fixtures
from state_commit import commit_intent, resolve_check
from turn_context import build_context


def sample(party, previous):
    case = fixtures.Fixture("playing", party=party, included=tuple(range(1, party + 1)))
    try:
        project = case.root
        for index in range(1, previous + 1):
            folder = project / "transactions" / f"{index:08d}"
            folder.mkdir()
            (folder / "status").write_bytes(b"committed\n")
        tx = f"{previous + 1:08d}"
        start = perf_counter_ns()
        context = build_context(project, "turn", actor="pc-01", known_configuration_revision=2)
        after_context = perf_counter_ns()
        resolve_check(project, tx, "roll-1", "1d20+2", "normal", 12, actor="pc-01")
        after_roll = perf_counter_ns()
        intent = {
            "schema_version": 1, "reason": "Проверка длительности хода",
            "expected_configuration_revision": context["configuration_revision"],
            "expected_save_revision": context["save_revision"],
            "transition": {"kind": "damage", "actor": "pc-01"},
            "mutations": [{"op": "hp-delta", "actor": "pc-01", "value": -1}],
        }
        (project / "transactions" / tx / "intent.json").write_bytes(
            json.dumps(intent, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        result = commit_intent(project, tx)
        finish = perf_counter_ns()
        reopened = build_context(project, "bootstrap")
        assert result["status"] == "PASS" and result["save_revision"] == reopened["save_revision"] == 6
        assert "- HP (current / max): 11 / 12" in (project / "characters/pc-01.md").read_text(encoding="utf-8")
        return [(finish - start) / 1e6, (after_context - start) / 1e6,
                (after_roll - after_context) / 1e6, (finish - after_roll) / 1e6]
    finally:
        case.close()


def main():
    print(platform.python_version(), platform.system(), flush=True)
    pristine = fixtures.Fixture("new")
    fixtures.ROOT = pristine.root
    try:
        start = perf_counter()
        print("warmup", sample(1, 0), flush=True)
        for previous, sizes in ((0, (1, 3, 12)), (100, (1, 3, 12)), (1000, (1,))):
            for party in sizes:
                rows = [sample(party, previous) for _ in range(3)]
                totals = [row[0] for row in rows]
                print(party, previous, "total,context,roll,intent+commit",
                      [[round(x, 1) for x in row] for row in rows], "medians",
                      [round(statistics.median(col), 1) for col in zip(*rows)], "spread",
                      [round(min(totals), 1), round(max(totals), 1)], flush=True)
                if perf_counter() - start > 245:
                    return
    finally:
        pristine.close()


if __name__ == "__main__":
    main()
