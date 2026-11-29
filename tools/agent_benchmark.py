"""Agent 自然语言鲁棒性小评测（同一意图，十种说法）。

为什么需要
----------
Agent 研发赛道不能只放一次"恰好跑通"的录屏。这份基准把用户可能说出口的
说法固定成用例，可重复地量出两件事：

    1. 离线兜底：没有模型时，场景锚定 + 参数抽取能不能认出来；
    2. 模型规划：接了 DeepSeek 时，能不能把句子翻成正确的场景/参数。

两种模式都输出 JSON（`runs/agent_benchmark_<mode>.json`），可直接贴进报告。

用法：
    .venv\\Scripts\\python.exe tools\\agent_benchmark.py
    .venv\\Scripts\\python.exe tools\\agent_benchmark.py --llm
    .venv\\Scripts\\python.exe tools\\agent_benchmark.py --llm --out runs/my_bench.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.agent_mcp import demand_from_text, duration_from_text  # noqa: E402
from agent.llm_planner import decide_next_action  # noqa: E402
from agent.scene_anchor import match_scene  # noqa: E402
from agent.state import AgentState  # noqa: E402

DEFAULT_CASES = ROOT / "demo" / "agent_benchmark_cases.json"
SCHEMA_VERSION = 1


def _checks(actual: dict[str, Any], expected: dict[str, Any]) -> dict[str, bool]:
    return {
        key: actual.get(key) == expected.get(key)
        for key in ("scene", "vph", "duration_s")
        if expected.get(key) is not None or actual.get(key) is not None
    }


def offline_case(case: dict[str, Any]) -> dict[str, Any]:
    text = str(case.get("text") or "")
    hit = match_scene(text)
    actual = {
        "scene": hit[0] if hit else None,
        "vph": demand_from_text(text),
        "duration_s": duration_from_text(text),
    }
    expected = {
        "scene": case.get("offline_expected_scene", case.get("expected_scene")),
        "vph": case.get("expected_vph"),
        "duration_s": case.get("expected_duration_s"),
    }
    checks = _checks(actual, expected)
    return {
        "id": case.get("id"),
        "text": text,
        "actual": actual,
        "expected": expected,
        "checks": checks,
        "passed": all(checks.values()),
    }


async def llm_case(case: dict[str, Any], llm: dict[str, str]) -> dict[str, Any]:
    text = str(case.get("text") or "")
    started = time.time()
    with tempfile.TemporaryDirectory() as tmp:
        state = AgentState.create(text, tmp)
        try:
            plan = await decide_next_action(llm, state)
        except Exception as exc:  # noqa: BLE001 - 单条失败不能让整份评测崩掉
            return {
                "id": case.get("id"),
                "text": text,
                "error": str(exc)[:300],
                "passed": False,
            }
    params = plan.get("params") or {}
    action = plan.get("action")
    actual = {
        # 只有真的决定 LOAD_SCENE 才算认出了场景；BUILD_NET 一律记 None
        "scene": params.get("scene_id") if action == "LOAD_SCENE" else None,
        "vph": demand_from_text(text),  # 代码会用原话覆盖模型参数，所以按原话评
        "duration_s": duration_from_text(text),
    }
    expected = {
        "scene": case.get("expected_scene"),
        "vph": case.get("expected_vph"),
        "duration_s": case.get("expected_duration_s"),
    }
    checks = _checks(actual, expected)
    return {
        "id": case.get("id"),
        "text": text,
        "action": action,
        "reason": plan.get("reason"),
        "planner": plan.get("planner"),
        "elapsed_s": round(time.time() - started, 3),
        "actual": actual,
        "expected": expected,
        "checks": checks,
        "passed": all(checks.values()),
    }


async def _run_llm_cases(cases: list[dict[str, Any]], llm: dict[str, str]) -> list[dict[str, Any]]:
    """共用一个事件循环：每条都 asyncio.run 会让 httpx 的客户端在循环关闭后回收，刷一屏警告。"""
    results = []
    for case in cases:
        results.append(await llm_case(case, llm))
    return results


def _llm_config() -> dict[str, str]:
    if not os.environ.get("OPENAI_API_KEY"):
        raise RuntimeError("需要 OPENAI_API_KEY；有本地 Key 时先 load local_env.bat")
    return {
        "base_url": os.environ.get("OPENAI_BASE_URL") or "https://api.deepseek.com",
        "model": os.environ.get("OPENAI_MODEL") or "deepseek-chat",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="跑 Agent 自然语言鲁棒性评测")
    parser.add_argument("--cases", default=str(DEFAULT_CASES))
    parser.add_argument("--llm", action="store_true", help="同时评模型规划（要 Key）")
    parser.add_argument("--out", default=None, help="结果 JSON 路径")
    args = parser.parse_args(argv)

    data = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    cases = data.get("cases") or []
    mode = "llm" if args.llm else "offline"

    results = []
    if args.llm:
        llm = _llm_config()
        results = asyncio.run(_run_llm_cases(cases, llm))
    else:
        results = [offline_case(case) for case in cases]

    passed = sum(1 for r in results if r.get("passed"))
    report = {
        "schema_version": SCHEMA_VERSION,
        "mode": mode,
        "model": os.environ.get("OPENAI_MODEL") if args.llm else None,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "total": len(results),
        "passed": passed,
        "hit_rate": round(passed / len(results), 4) if results else None,
        "results": results,
    }
    out = Path(args.out or (ROOT / "runs" / f"agent_benchmark_{mode}.json"))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"{'用例':<28}{'结果':<6}{'实际场景':<18}{'vph':>6}{'秒':>6}")
    print("-" * 70)
    for r in results:
        actual = r.get("actual") or {}
        print(
            f"{str(r.get('id')):<28}{('PASS' if r.get('passed') else 'FAIL'):<6}"
            f"{str(actual.get('scene')):<18}{str(actual.get('vph')):>6}"
            f"{str(actual.get('duration_s')):>6}"
        )
    print(f"\n{mode}: {passed}/{len(results)} = {report['hit_rate']:.1%}　报告：{out}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
