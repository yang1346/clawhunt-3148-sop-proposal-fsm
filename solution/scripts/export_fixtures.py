"""由 ``machines.py`` 重新生成 ``fixtures/*.json``。

这些 JSON 是**共享定义**：应用、测试（结构一致性）与 README 生成器都读它。
它们由本脚本从 ``machines.py`` 生成而不是手写，所以两者不可能漂移——
改了流转表却忘了重新生成，``tests/test_fixtures.py`` 会直接判红。

用法
----
    python scripts/export_fixtures.py          # 重写 fixtures/
    python scripts/export_fixtures.py --check  # 过期则退出码 1（CI 门禁）
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:  # 允许从任意目录运行
    sys.path.insert(0, str(ROOT))

from machines import MACHINES  # noqa: E402  （必须先做路径引导）

FIXTURE_DIR = ROOT / "fixtures"

#: 状态机名 → 夹具文件名（本单只有一台状态机）
FIXTURE_FILES = {
    "sop_improvement_proposal": "sop_proposal.json",
}


def render(machine_name: str) -> str:
    """Return the pretty-printed JSON fixture text for ``machine_name``."""
    machine = MACHINES[machine_name]
    payload = machine.to_dict()
    payload["_comment"] = (
        "自动生成，请勿手工编辑；修改 machines.py 后运行 scripts/export_fixtures.py"
    )
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def main(argv: list[str] | None = None) -> int:
    """Write (or verify) every fixture file and return a process exit code."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="verify without writing")
    args = parser.parse_args(argv)

    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    stale: list[str] = []
    for machine_name, filename in FIXTURE_FILES.items():
        target = FIXTURE_DIR / filename
        text = render(machine_name)
        current = target.read_text(encoding="utf-8") if target.exists() else None
        if current != text:
            stale.append(filename)
            if not args.check:
                target.write_text(text, encoding="utf-8", newline="\n")
    if args.check:
        if stale:
            print(f"stale fixtures: {stale}", file=sys.stderr)
            return 1
        print("fixtures up to date")
        return 0
    print(f"wrote {len(FIXTURE_FILES)} fixtures; changed: {stale or 'none'}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
