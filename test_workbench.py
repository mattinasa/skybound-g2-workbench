"""T4 工作台回归测试（标准库 unittest，无需额外依赖）。

跑法（项目根目录）：
    .venv\\Scripts\\python.exe -m unittest test_workbench -v
    .venv\\Scripts\\python.exe -m unittest            # 自动发现

覆盖范围：
    1. 场景数据完整性 + 第 4 个场景（twin_junction）能被数据驱动地加载
    2. 指令拼装：vph / flows 二选一不串味
    3. 校验拦截：参数越界、边 id 不存在、缺文件
    4. 对比区同条件判定（含 duration 键名回归）
    5. 一组坏样本 4/4 报错文案
    6. 侧边栏 UI（AppTest）：场景下拉、切场景不串参数、策略单选、运行按钮
    7. 整页冒烟：app_chat.py 能无异常渲染
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import compare_conditions as cc  # noqa: E402
import ui_workbench as wb  # noqa: E402
import run_bad_cases  # noqa: E402
from streamlit.testing.v1 import AppTest  # noqa: E402


def _sumo_ready() -> bool:
    """本机能不能真的启动 SUMO（不能就跳过实跑用例，而不是让测试报错）。"""
    try:
        from t5.run_case import find_sumo_tools

        find_sumo_tools()
        return True
    except Exception:  # noqa: BLE001 - 任何探测失败都视为没装
        return False


SCENES = ("single_test", "preset_grid3x3", "single_tls", "twin_junction")
TLS_SCENE = "single_tls"
FLOWS_ONLY_SCENE = "twin_junction"

# 只渲染侧边栏工作台，不启动 agent（比整页快很多，失败也更好定位）
SIDEBAR_SCRIPT = f"""
import sys
sys.path.insert(0, {str(ROOT)!r})
import ui_workbench
ui_workbench.render_workbench_sidebar()
"""


def run_sidebar() -> AppTest:
    at = AppTest.from_string(SIDEBAR_SCRIPT, default_timeout=60).run()
    return at


def scene_option(at: AppTest, scene_id: str) -> str:
    """在场景下拉里找到形如 '名称  (id)' 的选项文本。"""
    for option in at.selectbox(key="wb_scene_label").options:
        if option.endswith(f"({scene_id})"):
            return option
    raise AssertionError(f"下拉里没有场景 {scene_id}，实际选项：{at.selectbox(key='wb_scene_label').options}")


def pick_scene(at: AppTest, scene_id: str) -> AppTest:
    at.selectbox(key="wb_scene_label").select(scene_option(at, scene_id))
    return at.run()


def click_button(at: AppTest, label_part: str) -> AppTest:
    for button in at.button:
        if label_part in button.label:
            button.click()
            return at.run()
    raise AssertionError(f"没找到按钮：{label_part}，实际按钮：{[b.label for b in at.button]}")


def switch_engine(at: AppTest, scene_id: str, engine: str) -> AppTest:
    """切换运行方式。默认是 t5（直跑），对话链路的用例要先切到 agent。"""
    at.radio(key=f"wb_engine_{scene_id}").set_value(engine)
    return at.run()


# ---------------------------------------------------------------------------
# 1. 场景数据
# ---------------------------------------------------------------------------
class TestSceneData(unittest.TestCase):
    def test_index_has_all_scenes(self):
        ids = [s["id"] for s in wb.load_scene_index()]
        for scene_id in SCENES:
            self.assertIn(scene_id, ids)

    def test_every_scene_is_loadable(self):
        """索引里的每个场景都要能落到真实的 scene.json + net 文件。"""
        for entry in wb.load_scene_index():
            with self.subTest(scene=entry["id"]):
                meta = wb.load_scene_meta(entry["id"])
                self.assertTrue(meta, "scene.json 读不到")
                self.assertEqual(meta.get("id"), entry["id"])
                net = wb._scene_file(meta, "net")
                self.assertIsNotNone(net)
                self.assertTrue(net.exists(), f"路网文件不存在：{net}")
                self.assertGreater(len(wb.read_net_edges(net)), 0, "路网里没有可通行边")

    def test_flows_only_scene_has_no_vph_range(self):
        """twin_junction 故意只登记 flows，用来验证表单会走另一条分支。"""
        meta = wb.load_scene_meta(FLOWS_ONLY_SCENE)
        ranges = meta.get("param_ranges") or {}
        self.assertIn("flows", ranges)
        self.assertNotIn("vph", ranges)
        self.assertEqual(meta["default_params"]["routes"]["mode"], "flows")
        self.assertTrue(meta["tls"]["has_tls"])
        self.assertEqual(meta["tls"]["strategies"], [])

    def test_checker_naming_convention(self):
        """一组的脚本写死 single.* 文件名，只对 single_test 目录有效。"""
        self.assertTrue(wb.checker_supports_scene(ROOT / "scenes" / "single_test"))
        self.assertFalse(wb.checker_supports_scene(ROOT / "scenes" / FLOWS_ONLY_SCENE))

    def test_preset_scene_sides_match_geometry(self):
        """side 必须按车流行进方向写，否则 pair_demand 会退化（2026-11-08 修的 bug）。"""
        import sys

        sys.path.insert(0, str(ROOT / "tools"))
        import derive_sides

        for entry in wb.load_scene_index():
            if entry.get("type") == "imported":
                continue  # 导入场景的 exit side 是凑配对写的，不按几何
            with self.subTest(scene=entry["id"]):
                problems, _ = derive_sides.audit_scene(ROOT / entry["scene"])
                self.assertEqual(problems, [], "side 与路网几何不符")

    def test_pair_demand_spreads_over_exits(self):
        """twin_junction / grid3x3 曾经 5/6、8/12 个入口挤同一个出口。"""
        from t5.run_case import pair_demand

        for scene_id in (FLOWS_ONLY_SCENE, "preset_grid3x3"):
            with self.subTest(scene=scene_id):
                meta = wb.load_scene_meta(scene_id)
                pairs = pair_demand(meta)
                exits = {dst for _, dst in pairs}
                self.assertGreaterEqual(len(exits), 3, f"{scene_id} 出口没散开：{pairs}")

    def test_pair_demand_warns_when_degraded(self):
        """对向出口配不上时必须出声，不能悄悄把车全塞进第一个出口。"""
        import contextlib
        import io

        from t5.run_case import pair_demand

        scene = {
            "entry_edges": [{"id": "e1", "side": "东"}],
            "exit_edges": [{"id": "x1", "side": "南"}, {"id": "x2", "side": "北"}],
        }
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            pairs = pair_demand(scene)
        self.assertEqual(pairs, [("e1", "x1")])
        self.assertIn("退化", buf.getvalue())


# ---------------------------------------------------------------------------
# 2. 指令拼装
# ---------------------------------------------------------------------------
class TestInstruction(unittest.TestCase):
    def setUp(self):
        self.scene = wb.load_scene_meta("single_test")

    def test_vph_mode_does_not_leak_flows(self):
        params = {"mode": "vph", "vph": 800, "duration_s": 600, "seed": 7}
        text = wb.build_instruction("single_test", self.scene, params, None, "A0B0", None)
        self.assertIn("vehsPerHour=800", text)
        self.assertNotIn("flows=", text, "vph 模式不能同时下发 flows，否则指令自相矛盾")
        self.assertIn("duration=600s", text)
        self.assertIn("seed=7", text)
        self.assertIn("from=A0B0", text)

    def test_flows_mode_does_not_leak_vph(self):
        params = {"mode": "flows", "flows": 300, "duration_s": 900, "seed": 42}
        text = wb.build_instruction("single_test", self.scene, params, "static", None, None)
        self.assertIn("flows=300", text)
        self.assertNotIn("vehsPerHour", text)
        self.assertIn("Signal control strategy: static", text)

    def test_instruction_names_scene_and_files(self):
        text = wb.build_instruction("single_test", self.scene, {"mode": "vph", "vph": 600},
                                    None, None, None)
        self.assertIn("Use the existing scenario 'single_test'", text)
        self.assertIn("single.net.xml", text)


# ---------------------------------------------------------------------------
# 3. 校验拦截
# ---------------------------------------------------------------------------
class TestValidation(unittest.TestCase):
    def test_good_scene_passes(self):
        meta = wb.load_scene_meta("single_test")
        issues = wb.validate_scene(meta, {"mode": "vph", "vph": 600, "duration_s": 600, "seed": 42})
        self.assertEqual([m for level, m in issues if level == "error"], [])

    def test_vph_out_of_range(self):
        meta = wb.load_scene_meta("single_test")
        issues = wb.validate_scene(meta, {"mode": "vph", "vph": 99999, "duration_s": 600})
        errors = " ".join(m for level, m in issues if level == "error")
        self.assertIn("超过上限", errors)

    def test_duration_below_min(self):
        meta = wb.load_scene_meta("single_test")
        issues = wb.validate_scene(meta, {"mode": "vph", "vph": 600, "duration_s": 10})
        errors = " ".join(m for level, m in issues if level == "error")
        self.assertIn("小于下限", errors)

    def test_unknown_edge_in_routes(self):
        """车流里出现路网没有的边 id，必须被拦下。"""
        meta = wb.load_scene_meta("single_test")
        bad_routes = ROOT / "bad_cases" / "bad_wrong_edge.rou.xml"
        patched = dict(meta, routes=str(bad_routes.relative_to(ROOT)))
        issues = wb.validate_scene(patched, {"mode": "vph", "vph": 600})
        errors = " ".join(m for level, m in issues if level == "error")
        self.assertIn("不存在道路", errors)

    def test_missing_net_file(self):
        issues = wb.validate_scene({"net": "scenes/single_test/no_such.net.xml"}, {})
        self.assertIn("路网文件不存在", " ".join(m for level, m in issues if level == "error"))


# ---------------------------------------------------------------------------
# 4. 对比区同条件判定
# ---------------------------------------------------------------------------
def _settings(scene="single_tls", strategy="static", vph=2424, duration=600, seed=42):
    return {"scene": scene, "strategy": strategy,
            "params": {"mode": "vph", "vph": vph, "duration_s": duration, "seed": seed}}


class TestCompareConditions(unittest.TestCase):
    def test_strategy_is_not_judged(self):
        base = _settings(strategy="static")
        curr = _settings(strategy="actuated")
        rows = cc.condition_rows(base, curr)
        self.assertTrue(cc.is_same_condition(base, curr),
                        "策略是对比变量，不应被判为条件不一致")
        strategy_row = [r for r in rows if "信号策略" in r["条件项"]][0]
        self.assertEqual(strategy_row["一致"], "—")

    def test_duration_mismatch_detected(self):
        """回归：工作台参数键是 duration_s，早先读成 duration 导致该项永远显示一致。"""
        base = _settings(duration=600)
        curr = _settings(duration=900)
        self.assertEqual(cc.mismatched_items(cc.condition_rows(base, curr)), ["仿真时长 (s)"])

    def test_scene_and_seed_mismatch(self):
        base = _settings()
        curr = _settings(scene="single_test", seed=7)
        self.assertEqual(cc.mismatched_items(cc.condition_rows(base, curr)), ["场景", "随机种子"])

    def test_demand_mismatch_when_mode_differs(self):
        base = _settings(vph=600)
        curr = {"scene": "single_tls", "strategy": "actuated",
                "params": {"mode": "flows", "flows": 400, "duration_s": 600, "seed": 42}}
        self.assertIn("交通需求", cc.mismatched_items(cc.condition_rows(base, curr)))

    def test_missing_settings_is_not_same_condition(self):
        self.assertFalse(cc.is_same_condition(None, _settings()))
        self.assertFalse(cc.is_same_condition(_settings(), {}))

    def test_legacy_duration_key_supported(self):
        """早期快照可能只写了 duration，不能因此误报不一致。"""
        legacy = {"scene": "single_tls", "strategy": "static",
                  "params": {"vph": 2424, "duration": 600, "seed": 42}}
        self.assertTrue(cc.is_same_condition(legacy, _settings()))


# ---------------------------------------------------------------------------
# 4b. 并排对比视图（compare.json -> 两栏 + 一句话结论）
# ---------------------------------------------------------------------------
def _cmp_row(strategy, speed, wait, travel, loss, done, pct=None, result_json=None):
    row = {
        "strategy": strategy,
        "mean_speed_ms": speed,
        "avg_waiting_time_s": wait,
        "avg_travel_time_s": travel,
        "avg_time_loss_s": loss,
        "vehicles_completed": done,
        "result_json": result_json or f"runs/session_chat/compare/{strategy}/result.json",
    }
    if pct:
        row["delta_vs_first"] = pct
    return row


def _cmp(rows):
    return {
        "schema_version": 1,
        "baseline": rows[0]["strategy"],
        "rows": rows,
        "params": {"scene_id": "single_tls", "vph": 600, "duration_s": 600, "seed": 42},
    }


class TestComparisonView(unittest.TestCase):
    """并排面板的纯逻辑：只读 compare.json，不启动 Streamlit、不跑 SUMO。"""

    def _view(self):
        return wb.comparison_view(
            _cmp([
                _cmp_row("static", 8.876, 20.0, 120.0, 40.0, 80),
                _cmp_row("actuated", 11.095, 10.0, 100.0, 25.0, 92,
                         pct={"mean_speed_ms_pct": 24.99,
                              "avg_waiting_time_s_pct": -50.0,
                              "avg_travel_time_s_pct": -16.67}),
            ])
        )

    def test_two_columns_with_baseline_marked(self):
        view = self._view()
        self.assertEqual([c["name"] for c in view["columns"]], ["static", "actuated"])
        self.assertTrue(view["columns"][0]["is_baseline"])
        self.assertFalse(view["columns"][1]["is_baseline"])

    def test_baseline_column_has_no_delta(self):
        view = self._view()
        for item in view["columns"][0]["items"]:
            self.assertIsNone(item["delta"], f"基准列 {item['label']} 不该显示变化")

    def test_delta_color_follows_better_direction(self):
        """速度涨是改善（normal=绿），等待涨是变差（inverse 让负值显绿）。"""
        view = self._view()
        items = {i["label"]: i for i in view["columns"][1]["items"]}
        for label in ("平均速度", "完成车辆"):
            self.assertEqual(items[label]["delta_color"], "normal")
        for label in ("平均等待", "平均行程", "时间损失"):
            self.assertEqual(items[label]["delta_color"], "inverse")

    def test_missing_pct_is_computed_here(self):
        """T5 只给了速度/等待/行程三项百分比，时间损失与完成车辆由工作台补算。"""
        view = self._view()
        items = {i["label"]: i for i in view["columns"][1]["items"]}
        self.assertEqual(items["时间损失"]["delta"], "-37.5%")     # 25 / 40
        self.assertEqual(items["完成车辆"]["delta"], "+15.0%")     # 12 / 80
        self.assertEqual(items["平均速度"]["delta"], "+25.0%")

    def test_verdict_picks_faster_strategy(self):
        verdict = self._view()["verdict"]
        self.assertIn("actuated", verdict)
        self.assertIn("更优", verdict)
        self.assertIn("+25.0%", verdict)
        self.assertIn("-50.0%", verdict)

    def test_verdict_says_baseline_wins_when_it_does(self):
        view = wb.comparison_view(
            _cmp([
                _cmp_row("static", 12.0, 5.0, 90.0, 10.0, 99),
                _cmp_row("actuated", 9.0, 12.0, 130.0, 30.0, 85,
                         pct={"mean_speed_ms_pct": -25.0,
                              "avg_waiting_time_s_pct": 140.0,
                              "avg_travel_time_s_pct": 44.4}),
            ])
        )
        self.assertIn("没有带来改善", view["verdict"])

    def test_single_row_has_no_comparison(self):
        view = wb.comparison_view(_cmp([_cmp_row("static", 9.0, 5.0, 90.0, 10.0, 99)]))
        self.assertEqual(len(view["columns"]), 1)
        self.assertIn("没有可比对象", view["verdict"])

    def test_condition_text_lists_params(self):
        cond = self._view()["condition"]
        for bit in ("single_tls", "600 veh/h", "600 s", "seed 42"):
            self.assertIn(bit, cond)

    def test_missing_values_render_dash(self):
        view = wb.comparison_view(_cmp([
            {"strategy": "static", "mean_speed_ms": None},
            {"strategy": "actuated", "mean_speed_ms": 11.0},
        ]))
        self.assertEqual(view["columns"][0]["items"][0]["value"], "—")
        self.assertEqual(view["columns"][1]["items"][1]["value"], "—")

    def test_empty_comparison_is_safe(self):
        view = wb.comparison_view({})
        self.assertEqual(view["columns"], [])
        self.assertEqual(view["verdict"], "")
        wb.comparison_view({"rows": []})  # 不抛异常即可

    def test_detail_table_still_available(self):
        """原有单表作为「完整明细」保留，列名不变（导出 CSV 依赖它）。"""
        rows = wb._comparison_rows(_cmp([
            _cmp_row("static", 8.876, 20.0, 120.0, 40.0, 80),
            _cmp_row("actuated", 11.095, 10.0, 100.0, 25.0, 92,
                     pct={"mean_speed_ms_pct": 24.99,
                          "avg_waiting_time_s_pct": -50.0,
                          "avg_travel_time_s_pct": -16.67}),
        ]))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["速度变化"], "+24.99%")
        self.assertEqual(rows[0]["速度变化"], "基准")
        self.assertEqual(rows[1]["完成车辆"], 92)


# ---------------------------------------------------------------------------
# 4b'. 实验小结自动生成（t5/summary.py，纯文本拼装）
# ---------------------------------------------------------------------------
class TestSummary(unittest.TestCase):
    """小结是纯函数：同一份 JSON 永远出同一段文字，不调模型不联网。"""

    def setUp(self):
        from t5.summary import build_summary

        self.build = build_summary
        self.result = {
            "meta": {
                "scene_id": "single_tls",
                "params": {"vph": 600.0, "vph_per_approach": 150.0, "approaches": 4,
                           "duration_s": 600.0, "seed": 42, "strategy": "actuated"},
                "finished_at": "2026-12-02T10:00:00",
            },
            "metrics": {
                "mean_speed_ms": {"value": 11.0946, "kmh": 39.94, "method": "distance_weighted"},
                "avg_waiting_time_s": 1.49, "max_waiting_time_s": 5.0,
                "avg_travel_time_s": 35.59, "avg_time_loss_s": 5.67,
                "vehicles_completed": 96, "vehicles_inserted": 100,
                "completion_rate": 0.96, "throughput_vph": 576.0,
                "avg_queue_veh": 0.2, "max_queue_veh": 1.61,
            },
            "diagnostics": {"demand": {"vehicles_running_at_end": 4}},
        }
        self.comparison = {
            "params": {"scene_id": "single_tls", "vph": 600.0, "duration_s": 600.0, "seed": 42},
            "baseline": "actuated",
            "rows": [
                {"strategy": "actuated", "mean_speed_ms": 11.0946, "avg_waiting_time_s": 1.49,
                 "avg_travel_time_s": 35.59, "avg_time_loss_s": 5.67, "vehicles_completed": 96,
                 "avg_queue_veh": 0.2, "max_queue_veh": 1.61},
                {"strategy": "static", "mean_speed_ms": 8.8763, "avg_waiting_time_s": 10.34,
                 "avg_travel_time_s": 44.49, "avg_time_loss_s": 14.65, "vehicles_completed": 92,
                 "avg_queue_veh": 1.43, "max_queue_veh": 3.21,
                 "delta_vs_first": {"mean_speed_ms_pct": -19.99, "avg_waiting_time_s_pct": 593.96}},
            ],
        }

    def test_empty_inputs_return_empty_string(self):
        self.assertEqual(self.build(), "")
        self.assertEqual(self.build(None, {}), "")

    def test_single_run_has_condition_metrics_and_boundary(self):
        text = self.build(self.result)
        self.assertIn("场景 `single_tls`", text)
        self.assertIn("| 平均速度 | 11.09 m/s |", text)
        self.assertIn("| 完成车辆 | 96 辆 |", text)
        self.assertIn("distance_weighted", text)
        self.assertIn("7.5 m/辆", text)
        self.assertIn("仍有 4 辆在途", text)

    def test_comparison_has_two_columns_and_verdict(self):
        text = self.build(self.result, self.comparison)
        self.assertIn("| 指标 | actuated | static | 相对基准变化 |", text)
        self.assertIn("+594.0%", text)
        self.assertIn("**结论**", text)
        # 基准 actuated 均速最高，判据写明"基准仍最快"
        self.assertIn("基准 `actuated` 仍是最快的", text)
        self.assertNotIn("| 平均速度 | 11.09 m/s |\n", text)  # 单次表头不应出现

    def test_comparison_verdict_picks_best_when_challenger_wins(self):
        comparison = json.loads(json.dumps(self.comparison))
        comparison["rows"] = [comparison["rows"][1], comparison["rows"][0]]  # static 作基准
        text = self.build(self.result, comparison)
        self.assertIn("按平均速度判定 `actuated` 更优", text)
        self.assertIn("均速 +25.0%", text)

    def test_missing_fields_show_dash_not_zero(self):
        result = json.loads(json.dumps(self.result))
        result["metrics"] = {"mean_speed_ms": {"value": 11.09}, "avg_queue_veh": None}
        text = self.build(result)
        self.assertIn("| 平均排队 | — |", text)
        self.assertNotIn("| 平均排队 | 0.00 辆 |", text)

    def test_digits_zero_keeps_full_number(self):
        result = json.loads(json.dumps(self.result))
        result["metrics"]["vehicles_inserted"] = 100
        text = self.build(result)
        self.assertIn("| 投放车辆 | 100 辆 |", text)
        self.assertNotIn("| 投放车辆 | 1 辆 |", text)

    def test_real_demo_data_produces_same_numbers_as_page(self):
        """用真实 runs/compare 数据：小结数字必须与数据源一致（动态取数，重跑不失效）。"""
        cmp_path = ROOT / "runs" / "compare" / "compare.json"
        res_path = ROOT / "runs" / "compare" / "actuated" / "result.json"
        if not cmp_path.is_file() or not res_path.is_file():
            self.skipTest("本机没有 runs/compare 产物（demo 引导后再跑）")
        comparison = json.loads(cmp_path.read_text(encoding="utf-8"))
        result = json.loads(res_path.read_text(encoding="utf-8"))
        text = self.build(result, comparison)
        # 数字从 compare.json 现场取：小结显示的就是数据源里的原值（含单位与保留位数），
        # 而不是写死的具体值——runs/compare 重跑后本用例依然有效。
        checked = 0
        for row in comparison.get("rows") or []:
            if not isinstance(row, dict):
                continue
            for key, unit in (("mean_speed_ms", "m/s"), ("avg_queue_veh", "辆")):
                v = row.get(key)
                if isinstance(v, (int, float)):
                    self.assertIn(f"{v:,.2f} {unit}", text)
                    checked += 1
        self.assertGreaterEqual(checked, 2, "compare.json 可校验的数字过少")

    def test_summary_block_renders_download_button(self):
        """AppTest：小结折叠区与下载按钮渲染正常（只测这一块，不打包 runs 产物）。"""
        script = f"""
import sys
sys.path.insert(0, {str(ROOT)!r})
import ui_workbench as wb
wb.render_summary_block({json.dumps(self.result, ensure_ascii=False)},
                        {json.dumps(self.comparison, ensure_ascii=False)}, "single_tls")
"""
        at = AppTest.from_string(script).run()
        self.assertEqual(at.exception, [], [str(e) for e in at.exception])
        labels = [b.label for b in at.get("download_button")]
        self.assertTrue(any("实验小结" in label for label in labels), labels)
        self.assertTrue(any("实验小结" in e.label for e in at.expander))


# ---------------------------------------------------------------------------
# 4b''. 多轮实验展示（t5/series_view.py，纯函数拼装）
# ---------------------------------------------------------------------------
class TestSeriesView(unittest.TestCase):
    """series 展示只读 series.json：缺项「—」，结论原样透传，不自己算数。"""

    def setUp(self):
        from t5.series_view import (chart_frame, conclusion_lines, parse_vph_input,
                                    series_candidates, series_table_rows)
        self.candidates = series_candidates
        self.chart_frame = chart_frame
        self.table_rows = series_table_rows
        self.conclusion_lines = conclusion_lines
        self.parse_vph_input = parse_vph_input

    def test_parse_vph_input_accepts_plain_numbers(self):
        """侧边栏输入框是纯数字：300 600 900 必须解析成三个流量点。"""
        self.assertEqual(self.parse_vph_input("300 600 900"), [300.0, 600.0, 900.0])
        self.assertEqual(self.parse_vph_input("300,600,900"), [300.0, 600.0, 900.0])
        self.assertEqual(self.parse_vph_input("900 300 600 300"), [300.0, 600.0, 900.0])

    def test_parse_vph_input_rejects_single_and_out_of_range(self):
        """只给一个点、或全超出范围，返回 None（触发页面上的中文提示）。"""
        self.assertIsNone(self.parse_vph_input("300"))
        self.assertIsNone(self.parse_vph_input(""))
        self.assertIsNone(self.parse_vph_input("1 2"))

    def _doc(self):
        return {
            "schema_version": 1,
            "params": {"scene_id": "single_tls", "strategy": None,
                       "duration_s": 600.0, "seed": 42, "sweep_var": "vph",
                       "values": [300.0, 600.0]},
            "rows": [
                {"vph": 600.0, "strategy": "default", "mean_speed_ms": 8.876,
                 "avg_waiting_time_s": 10.34, "avg_travel_time_s": 44.49,
                 "vehicles_completed": 92, "avg_queue_veh": 1.43, "max_queue_veh": 3.21},
                {"vph": 300.0, "strategy": "default", "mean_speed_ms": 9.230,
                 "avg_waiting_time_s": 8.74, "avg_travel_time_s": 42.78,
                 "vehicles_completed": 46, "avg_queue_veh": None, "max_queue_veh": None},
            ],
            "conclusion": {"finding": "等待随流量上升，未观察到饱和拐点",
                           "boundary": "仅 single_tls × 600s × 种子42 成立",
                           "metrics_note": "排队按 7.5 m/辆折算"},
        }

    def _make_runs(self, payload_by_dir):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name) / "runs"
        base.mkdir()
        for name, payload in payload_by_dir.items():
            d = base / name
            d.mkdir()
            if payload is not None:
                text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
                (d / "series.json").write_text(text, encoding="utf-8")
        return base

    def test_candidates_sorted_desc_with_label(self):
        base = self._make_runs({
            "series_single_tls_20261202_100000": self._doc(),
            "series_single_tls_20261202_120000": self._doc(),
        })
        cands = self.candidates(base)
        self.assertEqual(len(cands), 2)
        self.assertIn("120000", cands[0]["dir"].name)  # 时间戳倒序，新的在前
        self.assertIn("默认配时", cands[0]["label"])   # strategy=None 显示默认配时
        self.assertIn("300/600", cands[0]["label"])
        self.assertIn("12:00:00", cands[0]["label"])

    def test_candidates_skip_broken_and_empty(self):
        base = self._make_runs({
            "series_bad_20261202_100000": "{not json",
            "series_empty_20261202_100000": {"schema_version": 1, "rows": []},
            "series_nojson_20261202_100000": None,
            "series_ok_20261202_100000": self._doc(),
        })
        cands = self.candidates(base)
        self.assertEqual([c["dir"].name for c in cands], ["series_ok_20261202_100000"])

    def test_chart_frame_sorts_by_vph_and_keeps_none(self):
        frame = self.chart_frame(self._doc())
        self.assertEqual(frame["流量 (veh/h)"], [300.0, 600.0])  # rows 输入乱序，按 vph 升序
        self.assertEqual(frame["平均等待 (s)"], [8.74, 10.34])
        self.assertIsNone(frame["平均排队 (辆)"][0])  # None 保持 None，不编 0
        self.assertEqual(frame["平均排队 (辆)"][1], 1.43)

    def test_chart_dataframe_keeps_values_not_nan(self):
        """折线数据必须按流量索引对齐：有值的点不能变成 NaN（否则线空白）。"""
        import pandas as pd
        from t5.series_view import chart_dataframe
        df = chart_dataframe(self._doc())
        self.assertEqual(list(df.index), [300.0, 600.0])
        self.assertEqual(df.loc[300.0, "平均等待 (s)"], 8.74)
        self.assertTrue(pd.isna(df.loc[300.0, "平均排队 (辆)"]))  # 缺数保持 NaN → 断线
        self.assertEqual(df.loc[600.0, "平均排队 (辆)"], 1.43)
        self.assertEqual(df.loc[600.0, "平均等待 (s)"], 10.34)

    def test_table_rows_dash_and_units(self):
        table = self.table_rows(self._doc())
        self.assertEqual(table[0],
                         ["流量", "均速", "平均等待", "平均行程", "完成车辆",
                          "平均排队", "峰值排队"])
        row300 = table[1]
        self.assertIn("300 veh/h", row300[0])
        self.assertIn("9.23 m/s", row300[1])
        self.assertEqual(row300[5], "—")  # 缺 avg_queue_veh → 「—」
        row600 = table[2]
        self.assertIn("1.43 辆", row600[5])

    def test_conclusion_lines_pass_through(self):
        lines = self.conclusion_lines(self._doc())
        joined = "\n".join(lines)
        self.assertIn("等待随流量上升，未观察到饱和拐点", joined)
        self.assertIn("仅 single_tls × 600s × 种子42 成立", joined)
        self.assertIn("排队按 7.5 m/辆折算", joined)

    def test_real_series_matches_source(self):
        """用真实 runs/series 数据：面板数字与 series.json 一致（动态取数，重跑不失效）。"""
        from t5.series_view import ROOT
        base = ROOT / "runs"
        real = self.candidates(base)
        if not real:
            self.skipTest("本机没有 runs/series_* 产物（多轮扫描跑一次后自动生效）")
        doc = real[0]["doc"]
        table = self.table_rows(doc)
        checked = 0
        for row in doc.get("rows") or []:
            v = row.get("avg_waiting_time_s")
            if isinstance(v, (int, float)):
                self.assertIn(f"{v:,.2f} s", [cell for trow in table[1:] for cell in trow])
                checked += 1
        self.assertGreaterEqual(checked, 1)

    def test_series_panel_renders_app(self):
        """AppTest：面板渲染正常——曲线/表格/结论/下载都在，无异常。"""
        runs_parent = self._make_runs({"series_single_tls_20261202_120000": self._doc()}).parent
        script = f"""
import sys
sys.path.insert(0, {str(ROOT)!r})
from pathlib import Path
import t5.series_view as sv
sv.ROOT = Path({str(runs_parent)!r})
import ui_workbench as wb
wb.render_series_panel()
"""
        at = AppTest.from_string(script).run()
        self.assertEqual(at.exception, [], [str(e) for e in at.exception])
        self.assertTrue(any("多轮实验" in (e.value or "") for e in at.markdown))
        self.assertTrue(any("等待随流量上升" in (e.value or "") for e in at.markdown))
        self.assertTrue(any("series.json" in b.label for b in at.get("download_button")))
        self.assertTrue(at.selectbox)


# ---------------------------------------------------------------------------
class TestDualMapView(unittest.TestCase):
    """双地图并排：只测帧拼装纯逻辑，不起 iframe、不连服务。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.static_dir = self.root / "runs" / "compare" / "static"
        self.actuated_dir = self.root / "runs" / "compare" / "actuated"
        for folder in (self.static_dir, self.actuated_dir):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "fcd.xml").write_text("<fcd/>", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _comparison(self, **overrides):
        rows = [
            {"strategy": "static", "mean_speed_ms": 8.88,
             "run_dir": str(self.static_dir)},
            {"strategy": "actuated", "mean_speed_ms": 11.09,
             "run_dir": str(self.actuated_dir)},
        ]
        for index, patch in enumerate(overrides.pop("rows_override", [])):
            rows[index].update(patch)
        return {"rows": rows, **overrides}

    def test_two_frames_with_titles_and_params(self):
        frames = wb.dual_map_frames(self._comparison(),
                                    map_url="http://127.0.0.1:5180",
                                    first_api="http://127.0.0.1:8765",
                                    second_api="http://127.0.0.1:8766")
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[0]["title"], "static · 基准 · 8.88 m/s")
        self.assertEqual(frames[1]["title"], "actuated · 11.09 m/s")
        # api 与 run 都要 URL 编码后放进查询串，前端用 URLSearchParams 读
        self.assertIn("api=http%3A%2F%2F127.0.0.1%3A8765", frames[0]["src"])
        self.assertIn("api=http%3A%2F%2F127.0.0.1%3A8766", frames[1]["src"])
        self.assertIn("run=", frames[0]["src"])
        self.assertIn("view=map", frames[0]["src"])
        self.assertTrue(frames[0]["src"].startswith("http://127.0.0.1:5180/?"))

    def test_missing_run_dir_returns_empty(self):
        frames = wb.dual_map_frames(
            self._comparison(rows_override=[{"run_dir": None}]))
        self.assertEqual(frames, [])

    def test_missing_fcd_returns_empty(self):
        (self.actuated_dir / "fcd.xml").unlink()
        frames = wb.dual_map_frames(self._comparison())
        self.assertEqual(frames, [])

    def test_single_row_returns_empty(self):
        comparison = self._comparison()
        comparison["rows"] = comparison["rows"][:1]
        self.assertEqual(wb.dual_map_frames(comparison), [])

    def test_none_comparison_returns_empty(self):
        self.assertEqual(wb.dual_map_frames(None), [])

    def test_speed_none_omitted_from_title(self):
        frames = wb.dual_map_frames(
            self._comparison(rows_override=[{"mean_speed_ms": None}]))
        self.assertEqual(frames[0]["title"], "static · 基准")


class TestReplayPicker(unittest.TestCase):
    """只做目录扫描与标签拼装，不连服务、不起前端。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "runs"
        self.root.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _make(self, name, *, scene="single_tls", strategy="actuated", vph=600,
              duration=600, speed=11.09, finished="2026-11-25T10:00:00", fcd=True):
        folder = self.root / name
        folder.mkdir(parents=True, exist_ok=True)
        payload = {
            "meta": {
                "scene_id": scene,
                "finished_at": finished,
                "params": {"strategy": strategy, "vph": vph,
                           "duration_s": duration, "seed": 42},
            },
            "metrics": {"mean_speed_ms": {"value": speed, "kmh": speed * 3.6}},
        }
        (folder / "result.json").write_text(json.dumps(payload), encoding="utf-8")
        if fcd:
            (folder / "fcd.xml").write_text("<fcd/>", encoding="utf-8")
        return folder

    def test_requires_both_result_and_fcd(self):
        self._make("has_both")
        self._make("no_fcd", fcd=False)
        items = wb.replay_candidates(self.root)
        self.assertEqual([i["run_dir"].name for i in items], ["has_both"])

    def test_label_carries_what_matters(self):
        self._make("one")
        label = wb.replay_candidates(self.root)[0]["label"]
        for bit in ("single_tls", "actuated", "600 veh/h", "600 s", "11.09 m/s"):
            self.assertIn(bit, label)
        self.assertNotIn("None", label)

    def test_duplicate_labels_get_suffix(self):
        self._make("a")
        self._make("b")
        labels = [i["label"] for i in wb.replay_candidates(self.root)]
        self.assertEqual(len(labels), 2)
        self.assertEqual(len(set(labels)), 2, "同参数两次运行不能在下拉里重名")
        self.assertTrue(labels[1].endswith("（#2）"))

    def test_sorted_by_finished_at_desc(self):
        self._make("old", finished="2026-11-20T09:00:00")
        self._make("new", finished="2026-11-25T21:30:00")
        names = [i["run_dir"].name for i in wb.replay_candidates(self.root)]
        self.assertEqual(names, ["new", "old"])

    def test_broken_result_json_is_skipped(self):
        folder = self.root / "broken"
        folder.mkdir()
        (folder / "result.json").write_text("{not json", encoding="utf-8")
        (folder / "fcd.xml").write_text("<fcd/>", encoding="utf-8")
        self._make("ok")
        self.assertEqual([i["run_dir"].name for i in wb.replay_candidates(self.root)], ["ok"])

    def test_empty_dir_returns_empty(self):
        self.assertEqual(wb.replay_candidates(self.root), [])

    def test_underscore_dirs_are_hidden(self):
        """_test_* / _demo_backup_* 是测试与备份产物，不该出现在"选哪次回放"里。"""
        self._make("_test_t5_service")
        self._make("_demo_backup_single_tls")
        self._make("session_chat")
        names = [i["run_dir"].name for i in wb.replay_candidates(self.root)]
        self.assertEqual(names, ["session_chat"])

    def test_same_dir_handles_windows_paths(self):
        self.assertFalse(wb._same_dir("", self.root))
        self.assertTrue(wb._same_dir(self.root, self.root))
        if os.name == "nt":
            self.assertTrue(wb._same_dir("C:/Temp/Runs", "c:\\temp\\runs"))


# ---------------------------------------------------------------------------
# 5. 一组坏样本
# ---------------------------------------------------------------------------
class TestBadCases(unittest.TestCase):
    def test_all_bad_samples_report_expected_errors(self):
        results = run_bad_cases.run_all(verbose=False)
        failed = [(r["case"], r["missing"], r["exit"]) for r in results if not r["ok"]]
        self.assertEqual(failed, [], f"坏样本没有按预期报错：{failed}")

    def test_good_scene_passes_with_exit_zero(self):
        code, output = wb.run_check_scene(wb.find_check_scene(),
                                          ROOT / "scenes" / "single_test")
        self.assertEqual(code, 0, output[-400:])
        self.assertIn("🎉", output)

    def test_run_check_scene_accepts_target_file(self):
        """target 参数把单个文件交给脚本校验（argv[1]），供 UI 上传坏样本时复用。"""
        code, output = wb.run_check_scene(
            wb.find_check_scene(),
            ROOT / "scenes" / "single_test",
            ROOT / "bad_cases" / "bad_wrong_edge.rou.xml",
        )
        self.assertNotEqual(code, 0)
        self.assertIn("不存在道路", output)

    def test_checker_survives_ansi_pipe(self):
        """回归：Windows 管道默认按 ANSI 代码页编码，check_scene.py 的 ❌ 曾把它冲崩，
        precheck/坏样本因此报"校验失败"——其实是脚本没跑完。"""
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "gbk"  # 模拟最坏情况：环境强制 GBK
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "check_scene.py"),
             str(ROOT / "bad_cases" / "bad_wrong_edge.rou.xml")],
            cwd=str(ROOT / "scenes" / "single_test"),
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
            timeout=60,
        )
        combined = (proc.stdout or "") + (proc.stderr or "")
        self.assertNotIn("UnicodeEncodeError", combined)
        self.assertIn("不存在道路", combined)


# ---------------------------------------------------------------------------
# 5b. 一组 V1.2 接入：场景文件必须与我们库里的一致，指标口径必须算出同一个数
# ---------------------------------------------------------------------------
class TestGroup1V12(unittest.TestCase):
    """一组 V1.2 自带 run_scene + 指标计算，这组用例防止"两组两个数"。"""

    G1 = ROOT / "integration" / "group1_v12"

    def test_package_is_vendored(self):
        for name in ("run_scene.py", "check_scene.py", "docs/README.md",
                     "test_data/sample_outputs/single_metrics.json"):
            self.assertTrue((self.G1 / name).is_file(), f"一组 V1.2 缺少 {name}")

    def test_scene_files_match_our_scenes(self):
        """一组声明 single.* / cross.* 与 V1.1 一致；对不上说明有人改过场景，必须同步。"""
        import hashlib

        pairs = [
            ("scenes/single_test/single.net.xml", "single.net.xml"),
            ("scenes/single_test/single.rou.xml", "single.rou.xml"),
            ("scenes/cross_test/cross.net.xml", "cross.net.xml"),
            ("scenes/cross_test/cross.rou.xml", "cross.rou.xml"),
        ]
        for ours, theirs in pairs:
            a = hashlib.md5((ROOT / ours).read_bytes()).hexdigest()
            b = hashlib.md5((self.G1 / theirs).read_bytes()).hexdigest()
            self.assertEqual(a, b, f"{ours} 与一组包里的 {theirs} 不一致")

    @unittest.skipUnless(_sumo_ready(), "本机没有 SUMO，跳过跨组对账")
    def test_crosscheck_single_matches(self):
        """一份 tripinfo，两套实现，均速/完成数/等待必须一致。"""
        import sys as _sys
        _sys.path.insert(0, str(ROOT / "tools"))
        import crosscheck_group1 as cc

        report = cc.crosscheck(
            ROOT / "scenes" / "single_test" / "single.sumocfg",
            end=600, seed=42, out_dir=ROOT / "runs" / "_test_crosscheck",
        )
        self.assertTrue(report["ok"], [r for r in report["rows"] if not r["ok"]])
        by_name = {r["metric"]: r for r in report["rows"]}
        self.assertAlmostEqual(by_name["mean_speed_m_s"]["group1"],
                               by_name["mean_speed_m_s"]["t5"], places=3)
        self.assertEqual(by_name["completed_trips"]["group1"],
                         by_name["completed_trips"]["t5"])


# ---------------------------------------------------------------------------
# 6. 侧边栏 UI（AppTest）
# ---------------------------------------------------------------------------
class TestSidebarUI(unittest.TestCase):
    def test_renders_all_scenes(self):
        at = run_sidebar()
        self.assertEqual(list(at.exception), [])
        options = at.selectbox(key="wb_scene_label").options
        for scene_id in SCENES:
            self.assertTrue(any(o.endswith(f"({scene_id})") for o in options),
                            f"下拉缺少 {scene_id}：{options}")

    def test_default_values_come_from_scene_json(self):
        at = run_sidebar()
        self.assertEqual(at.number_input(key="wb_vph_single_test").value, 600)
        self.assertEqual(at.number_input(key="wb_duration_single_test").value, 600)
        self.assertEqual(at.number_input(key="wb_seed_single_test").value, 42)

    def test_tls_scene_shows_strategy_radio(self):
        at = pick_scene(run_sidebar(), TLS_SCENE)
        radio = at.radio(key=f"wb_strategy_{TLS_SCENE}")
        self.assertEqual(radio.options, ["actuated", "static"])
        self.assertEqual(at.number_input(key=f"wb_vph_{TLS_SCENE}").value, 2424)

    def test_flows_only_scene_hides_mode_radio(self):
        """第 4 个场景只登记 flows：应只出现车辆总数输入，没有需求模式单选。"""
        at = pick_scene(run_sidebar(), FLOWS_ONLY_SCENE)
        self.assertEqual([r.key for r in at.radio if r.key.startswith("wb_mode_")], [])
        self.assertEqual(at.number_input(key=f"wb_flows_{FLOWS_ONLY_SCENE}").value, 320)
        self.assertEqual(at.number_input(key=f"wb_duration_{FLOWS_ONLY_SCENE}").value, 900)

    def test_scene_without_strategies_shows_caption(self):
        at = pick_scene(run_sidebar(), FLOWS_ONLY_SCENE)
        self.assertEqual([r.key for r in at.radio if r.key.startswith("wb_strategy_")], [])
        captions = " ".join(c.value for c in at.caption)
        self.assertIn("未登记可选策略", captions)

    def test_switching_scene_does_not_leak_params(self):
        """回归：切场景时 vph 曾串台（single_test 的 600 盖掉 single_tls 的 2424）。

        注意行为边界：切走再切回，Streamlit 会清理未渲染控件的 state，
        所以回到原场景时显示的是该场景的**默认值**（不是上次填的 1200）。
        唯一不可接受的是"把 1200 带进别的场景"，这条必须有断言。
        """
        at = run_sidebar()
        at.number_input(key="wb_vph_single_test").set_value(1200).run()
        self.assertEqual(at.number_input(key="wb_vph_single_test").value, 1200)
        at = pick_scene(at, TLS_SCENE)
        self.assertEqual(at.number_input(key=f"wb_vph_{TLS_SCENE}").value, 2424,
                         "切到 single_tls 后应使用它自己的默认值")
        at = pick_scene(at, FLOWS_ONLY_SCENE)
        self.assertEqual(at.number_input(key=f"wb_flows_{FLOWS_ONLY_SCENE}").value, 320)
        at = pick_scene(at, "single_test")
        self.assertEqual(at.number_input(key="wb_vph_single_test").value, 600,
                         "切回原场景时回到该场景默认值，不能残留任何别的场景的数字")

    def test_run_button_publishes_instruction(self):
        at = pick_scene(run_sidebar(), TLS_SCENE)
        at = switch_engine(at, TLS_SCENE, "agent")
        at = click_button(at, "用这些设置运行")
        try:
            pending = at.session_state["pending_prompt"]
            settings = at.session_state["workbench_settings"]
        except KeyError as exc:  # pragma: no cover - 失败路径
            self.fail(f"点运行后没有写入 session_state：{exc}")
        self.assertIn("Use the existing scenario 'single_tls'", pending)
        self.assertEqual(settings["scene"], TLS_SCENE)
        self.assertEqual(settings["params"]["vph"], 2424)
        self.assertEqual(settings["strategy"], "actuated")

    def test_validation_button_on_managed_scene_passes(self):
        at = run_sidebar()
        at = switch_engine(at, "single_test", "agent")
        at = click_button(at, "校验拦截")
        self.assertEqual([e.value for e in at.error], [])
        self.assertTrue(any("校验完美通过" in s.value for s in at.success))

    def test_validation_button_skips_foreign_naming(self):
        """非 single.* 命名的场景不能误报"缺失核心文件"。"""
        at = pick_scene(run_sidebar(), FLOWS_ONLY_SCENE)
        at = switch_engine(at, FLOWS_ONLY_SCENE, "agent")
        at = click_button(at, "校验拦截")
        self.assertEqual([e.value for e in at.error], [])
        self.assertIn("文件命名不符合标准格式", " ".join(c.value for c in at.caption))


# ---------------------------------------------------------------------------
# 7. T5 直跑：工作台的单一数字出口
# ---------------------------------------------------------------------------
PANEL_SCRIPT = f"""
import sys
sys.path.insert(0, {str(ROOT)!r})
import ui_workbench
ui_workbench.render_t5_result_panel()
"""


class TestT5Engine(unittest.TestCase):
    def setUp(self):
        self.service = wb.t5_service
        self.assertIsNotNone(self.service, f"t5.service 导入失败：{wb._T5_IMPORT_ERROR}")

    def test_default_engine_is_direct_run(self):
        """默认落在 T5 直跑：组员打开工作台点一下就能出数，不必先配 LLM。"""
        at = run_sidebar()
        self.assertEqual(at.radio(key="wb_engine_single_test").value, "t5")
        self.assertTrue(any("运行并出指标" in b.label for b in at.button))

    def test_t5_mode_hides_edge_selectors(self):
        """T5 靠场景声明的进出口配对，起终点下拉只在对话模式出现。"""
        at = run_sidebar()
        self.assertEqual([s.key for s in at.selectbox if s.key.startswith("wb_from_")], [])

    def test_agent_mode_restores_instruction_and_edges(self):
        at = switch_engine(run_sidebar(), "single_test", "agent")
        self.assertTrue(any("用这些设置运行" in b.label for b in at.button))
        self.assertTrue(any(s.key.startswith("wb_from_") for s in at.selectbox))

    def test_flows_fold_to_vph(self):
        """车辆总数口径要能折成 T5 的 veh/h，否则 flows-only 场景跑不了。"""
        vph, note = wb.t5_demand({"flows": 600, "duration_s": 900})
        self.assertAlmostEqual(vph, 2400.0, places=3)
        self.assertIn("2400", note)
        self.assertEqual(wb.t5_demand({"vph": 600}), (600.0, ""))

    def test_validate_t5_ignores_missing_routes(self):
        """T5 自己生成车流，场景里 rou 文件缺失不该拦它。"""
        scene = wb.load_scene_meta("preset_grid3x3")
        issues = wb.validate_scene(scene, {"flows": 600, "duration_s": 600}, engine="t5")
        self.assertEqual([m for lv, m in issues if lv == "error"], [])
        # 同一场景按对话链路口径校验时，缺车流文件会被指出（两条路径的差异要说清）
        agent_errors = [m for lv, m in wb.validate_scene(scene, {"flows": 600}, engine="agent") if lv == "error"]
        self.assertTrue(all("车流" in m for m in agent_errors), agent_errors)

    def test_validate_t5_flags_missing_entry_exit(self):
        scene = {"net": "scenes/single_test/single.net.xml", "entry_edges": [], "exit_edges": []}
        errors = [m for lv, m in wb.validate_scene(scene, {}, engine="t5") if lv == "error"]
        # 面向用户的文案不再出现字段名，断言改成"入口/出口边"
        self.assertTrue(any("入口/出口边" in m for m in errors), errors)

    def test_check_runnable_rejects_unknown_scene(self):
        ok, reason = self.service.check_runnable("no_such_scene")
        self.assertFalse(ok)
        self.assertIn("未知场景", reason)

    def test_every_registered_scene_is_runnable(self):
        """场景库里的每个场景都必须能被 T5 跑（否则工作台会有一半是死按钮）。"""
        for scene_id in wb.load_scene_index():
            ok, reason = self.service.check_runnable(scene_id["id"])
            self.assertTrue(ok, f"{scene_id['id']} 不能直跑：{reason}")
            info = self.service.scene_summary(scene_id["id"])
            self.assertGreater(info["entry_edges"], 0)

    def test_reset_outputs_keeps_protected_files(self):
        tmp = ROOT / "runs" / "_test_reset"
        tmp.mkdir(parents=True, exist_ok=True)
        (tmp / "result.json").write_text("{}", encoding="utf-8")
        (tmp / "index.json").write_text("{}", encoding="utf-8")
        (tmp / "tripinfo.xml").write_text("<x/>", encoding="utf-8")
        removed = self.service.reset_outputs(tmp)
        self.assertIn("result.json", removed)
        self.assertTrue((tmp / "index.json").exists(), "index.json 不该被清掉")
        self.assertFalse((tmp / "tripinfo.xml").exists())

    def test_build_comparison_contract_is_frozen(self):
        """compare.json 的字段契约：只增不改，路径必须是仓库相对路径。"""
        import t5.run_case as rc

        def fake(strategy, speed, queue_avg, queue_max):
            return {
                "_out_dir": str(ROOT / "runs" / "compare" / strategy),
                "meta": {"params": {"strategy": strategy}},
                "metrics": {
                    "mean_speed_ms": {"value": speed},
                    "avg_waiting_time_s": 1.49 if strategy == "actuated" else 10.34,
                    "max_waiting_time_s": 5.0,
                    "avg_travel_time_s": 35.59,
                    "avg_time_loss_s": 5.67,
                    "vehicles_completed": 96,
                    "avg_queue_veh": queue_avg,
                    "max_queue_veh": queue_max,
                },
            }

        comp = rc.build_comparison([fake("actuated", 11.09, 0.2, 1.61),
                                    fake("static", 8.87, 1.43, 3.21)])
        self.assertEqual(comp["schema_version"], 1)
        self.assertEqual(comp["baseline"], "actuated")

        old_fields = {
            "strategy", "mean_speed_ms", "avg_waiting_time_s", "max_waiting_time_s",
            "avg_travel_time_s", "avg_time_loss_s", "vehicles_completed",
        }
        for row in comp["rows"]:
            self.assertTrue(old_fields.issubset(row), f"老字段丢了：{old_fields - set(row)}")
            self.assertIn("avg_queue_veh", row)
            self.assertIn("max_queue_veh", row)
            self.assertIn("run_dir", row)
            # 换台机器不能断：路径必须是仓库相对，且用正斜杠
            self.assertFalse(Path(row["result_json"]).is_absolute(), row["result_json"])
            self.assertFalse(Path(row["run_dir"]).is_absolute(), row["run_dir"])
            self.assertNotIn("\\", row["result_json"])
        self.assertEqual(comp["rows"][0]["result_json"], "runs/compare/actuated/result.json")
        self.assertEqual(comp["rows"][0]["run_dir"], "runs/compare/actuated")
        self.assertNotIn("delta_vs_first", comp["rows"][0], "基准行不该有 delta")
        self.assertEqual(
            set(comp["rows"][1]["delta_vs_first"]),
            {"mean_speed_ms_pct", "avg_waiting_time_s_pct", "avg_travel_time_s_pct"},
        )

    def test_queue_stats_converts_length_to_vehicles(self):
        """SUMO 只给排队长度（米），指标要给车辆数：7.5 m/辆，且只算进口道。"""
        import t5.metrics as metrics

        tmp = Path(tempfile.mkdtemp()) / "queue.xml"
        tmp.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<queue-export>\n"
            '  <data timestep="0.00"><lanes>'
            '<lane id="right0A0_0" queueing_length="0.00"/>'
            '<lane id="A0left0_0" queueing_length="15.00"/>'
            "</lanes></data>\n"
            '  <data timestep="1.00"><lanes>'
            '<lane id="right0A0_0" queueing_length="7.50"/>'
            '<lane id="top0A0_0" queueing_length="7.50"/>'
            "</lanes></data>\n"
            "</queue-export>\n",
            encoding="utf-8",
        )
        steps = metrics.parse_queue(str(tmp), ["right0A0", "top0A0"])
        # 出口边 A0left0 的 15 m 必须被排除
        self.assertEqual([s["length_m"] for s in steps], [0.0, 15.0])
        stats = metrics.queue_stats(steps)
        self.assertAlmostEqual(stats["avg_queue_veh"], 1.0, places=3)   # (0 + 2 辆) / 2 秒
        self.assertAlmostEqual(stats["max_queue_veh"], 2.0, places=3)
        self.assertEqual(stats["samples"], 2)

    def test_compare_dir_is_independent_of_session_chat(self):
        """对比产物必须搬出 session_chat——那个目录每次单跑都会被清。"""
        compare_dir = self.service.DEFAULT_COMPARE_DIR
        self.assertNotEqual(compare_dir, self.service.DEFAULT_OUT_DIR)
        self.assertNotIn("session_chat", str(compare_dir))

    def test_demo_compare_snapshot_matches_contract(self):
        """入库的样例数据必须和真跑出来同构，否则宋的页面联调完到真数据上又崩。"""
        demo = ROOT / "demo" / "compare"
        manifest = demo / "compare.json"
        self.assertTrue(manifest.is_file(), "缺 demo/compare/compare.json")
        data = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], 1)
        self.assertGreaterEqual(len(data["rows"]), 2)
        for row in data["rows"]:
            for key in ("strategy", "mean_speed_ms", "avg_queue_veh", "max_queue_veh",
                        "result_json", "run_dir"):
                self.assertIn(key, row, f"{row.get('strategy')} 缺 {key}")
            self.assertTrue((ROOT / row["result_json"]).is_file(), row["result_json"])
            for name in ("fcd.xml", "tls_states.xml", "tripinfo.xml", "summary.xml",
                         "edgedata.xml", "queue.xml", "sim.sumocfg"):
                self.assertTrue((ROOT / row["run_dir"] / name).is_file(),
                                f"{row['run_dir']} 缺 {name}")

    def test_dashboard_patch_maps_metrics(self):
        result = {
            "metrics": {
                "mean_speed_ms": {"value": 8.876, "kmh": 31.95},
                "avg_travel_time_s": 44.49,
                "vehicles_completed": 92,
            },
            "meta": {"params": {}},
        }
        patch = self.service.dashboard_patch(result)
        self.assertEqual(patch["mean_speed"]["value"], "8.876 m/s")
        self.assertEqual(patch["travel_time"]["value"], "44.5 s")
        self.assertEqual(patch["completed_trips"]["value"], "92")
        self.assertNotIn("co2", patch, "T5 不产排放，不能把 CO2 覆盖成空值")

    def test_result_panel_is_silent_without_run(self):
        at = AppTest.from_string(PANEL_SCRIPT, default_timeout=30).run()
        self.assertEqual(list(at.exception), [])
        self.assertEqual(len(at.metric), 0)

    def test_result_panel_renders_metrics_and_comparison(self):
        """把一份 result.json 塞进 session_state，面板要能给出四张卡 + 对比表。"""
        at = AppTest.from_string(PANEL_SCRIPT, default_timeout=30)
        at.session_state["t5_result"] = {
            "metrics": {
                "mean_speed_ms": {"value": 11.095, "kmh": 39.94, "method": "distance_weighted",
                                  "alternatives": {"mean_of_ratios": 11.269, "summary_last_row": 10.91}},
                "avg_waiting_time_s": 1.49,
                "max_waiting_time_s": 12.0,
                "avg_travel_time_s": 40.1,
                "avg_time_loss_s": 4.2,
                "vehicles_completed": 96,
                "vehicles_inserted": 100,
                "completion_rate": 0.96,
                "throughput_vph": 576.0,
            },
            "diagnostics": {"speed_method_spread": {"spread_pct": 1.56}},
            "meta": {"scene_id": "single_tls", "params": {"vph": 600, "vph_per_approach": 150,
                                                          "duration_s": 600, "seed": 42,
                                                          "strategy": "actuated"}},
            "_out_dir": str(ROOT / "runs" / "session_chat"),
        }
        at.session_state["t5_comparison"] = {
            "baseline": "actuated",
            "rows": [
                {"strategy": "actuated", "mean_speed_ms": 11.095, "avg_waiting_time_s": 1.49,
                 "avg_travel_time_s": 40.1, "avg_time_loss_s": 4.2, "vehicles_completed": 96},
                {"strategy": "static", "mean_speed_ms": 8.876, "avg_waiting_time_s": 10.34,
                 "avg_travel_time_s": 44.49, "avg_time_loss_s": 14.65, "vehicles_completed": 92,
                 "delta_vs_first": {"mean_speed_ms_pct": -20.0,
                                    "avg_waiting_time_s_pct": 593.96,
                                    "avg_travel_time_s_pct": 10.95}},
            ],
        }
        at.run()
        self.assertEqual(list(at.exception), [])
        values = [m.value for m in at.metric]
        self.assertIn("11.095 m/s", values)
        self.assertIn("96.0%", values)
        self.assertEqual(len(at.dataframe), 1, "对比表应渲染成一张表")
        self.assertIn("static", str(at.dataframe[0].value))

    @unittest.skipUnless(_sumo_ready(), "本机没有 SUMO，跳过实跑用例")
    def test_run_once_produces_result_json(self):
        """真跑一次（120 s，无信号场景）：证明工作台这条路的执行层是通的。"""
        out = ROOT / "runs" / "_test_t5_service"
        result = self.service.run_once("single_test", vph=600, duration=120, out_dir=out)
        self.assertTrue((out / "result.json").exists())
        self.assertGreater(result["metrics"]["mean_speed_ms"]["value"], 0)
        self.assertIsNotNone(result["metrics"].get("completion_rate"))
        self.assertEqual(result["meta"]["params"]["vph"], 600)

    @unittest.skipUnless(_sumo_ready(), "本机没有 SUMO，跳过端到端用例")
    def test_run_button_end_to_end(self):
        """端到端：工作台点「运行并出指标」→ SUMO 真跑 → session_state 里有 result。"""
        at = pick_scene(run_sidebar(), "single_test")
        # 180 s 才够车跑完全程（单路口行程约 45 s，60 s 时 tripinfo 是空的）
        at.number_input(key="wb_duration_single_test").set_value(180)
        at = at.run()
        at = click_button(at, "运行并出指标")
        self.assertEqual([e.value for e in at.error], [])
        try:
            result = at.session_state["t5_result"]
            settings = at.session_state["workbench_settings"]
        except KeyError:
            self.fail("点运行后没有写入 t5_result / workbench_settings")
        self.assertIsNotNone(result, "点运行后 session_state 里没有结果")
        self.assertGreater(result["metrics"]["mean_speed_ms"]["value"], 0)
        self.assertEqual(settings["engine"], "t5")
        self.assertEqual(settings["scene"], "single_test")


# ---------------------------------------------------------------------------
# 8. 整页冒烟
# ---------------------------------------------------------------------------
class TestFullApp(unittest.TestCase):
    def test_app_renders_without_exception(self):
        at = AppTest.from_file(str(ROOT / "app_chat.py"), default_timeout=90).run()
        self.assertEqual(list(at.exception), [])
        self.assertEqual(at.selectbox(key="wb_scene_label").options[0],
                         "2x2 网格测试场景（一组提供）  (single_test)")


# ---------------------------------------------------------------------------
# 9. 标准文件导入（scene_import）
# ---------------------------------------------------------------------------
TMP_SCENE = "t4_test_import_tmp"


class TestSceneImportLogic(unittest.TestCase):
    """纯逻辑部分：解析、方位归一、去重、回滚——不需要 SUMO。"""

    def setUp(self):
        import scene_import

        self.si = scene_import
        # 导入用例会登记到真实的 scenes/index.json，登记时 updated_at 会变；
        # 结束时原样写回，别让"跑个测试"变成 git status 里的一条脏改动。
        self._index_path = ROOT / "scenes" / "index.json"
        self._index_backup = self._index_path.read_text(encoding="utf-8")

    def tearDown(self):
        self._index_path.write_text(self._index_backup, encoding="utf-8")

    def test_classify_uploaded_names(self):
        cases = {
            "x.net.xml": "net",
            "x.rou.xml": "routes",
            "x.sumocfg": "cfg",
            "demand.csv": "csv",
            "tls_static.add.xml": "add",
            "readme.txt": "other",
        }
        for name, expect in cases.items():
            self.assertEqual(self.si.classify(name), expect, name)

    def test_read_od_pairs_from_group1_routes(self):
        pairs = self.si.read_od_pairs(ROOT / "scenes" / "single_test" / "single.rou.xml")
        self.assertEqual(len(pairs), 1)
        self.assertEqual((pairs[0]["from"], pairs[0]["to"]), ("A0B0", "A1A0"))
        self.assertEqual(pairs[0]["vph"], 600.0)

    def test_read_demand_csv_accepts_group1_header(self):
        rows, notes = self.si.read_demand_csv(ROOT / "tools" / "demand.example.csv")
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["from"], "A0B0")
        self.assertTrue(any("标准格式" in n for n in notes))

    def test_read_demand_csv_accepts_doc_header(self):
        tmp = ROOT / "runs" / "test_doc_header.csv"
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text("from_edge,to_edge,vph,begin,end\nA0B0,A1A0,600,0,600\n", encoding="utf-8")
        try:
            rows, notes = self.si.read_demand_csv(tmp)
        finally:
            tmp.unlink(missing_ok=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["vph"], 600.0)
        self.assertTrue(any("vph" in n for n in notes))

    def test_read_demand_csv_rejects_wrong_header(self):
        with self.assertRaises(self.si.ImportProblem):
            self.si.read_demand_csv(ROOT / "bad_cases" / "bad_csv_data.csv")

    def test_merge_pairs_sums_duplicate_od(self):
        merged = self.si.merge_pairs([
            {"from": "A", "to": "B", "vph": 600.0, "end": 300},
            {"from": "A", "to": "B", "vph": 50.0, "end": 600},
            {"from": "C", "to": "D", "vph": 100.0, "end": 600},
        ])
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["vph"], 650.0)
        self.assertEqual(merged[0]["end"], 600)
        self.assertEqual(merged[1]["from"], "C")

    def test_side_is_normalised_to_four_directions(self):
        self.assertEqual(self.si.travel_side(10, 1), "东")
        self.assertEqual(self.si.travel_side(-10, 1), "西")
        self.assertEqual(self.si.travel_side(1, 10), "北")
        self.assertEqual(self.si.travel_side(1, -10), "南")

    def test_safe_scene_id_dedupes(self):
        self.assertEqual(self.si.safe_scene_id("My Net.net.xml"), "import_my_net")
        self.assertEqual(self.si.safe_scene_id("My Net.net.xml", {"import_my_net"}),
                         "import_my_net_2")

    def test_preview_maps_single_test_to_one_od(self):
        """验收第 2 条的前提：导入 single.* 三件套后 OD 与预设场景一致。"""
        info = self.si.preview(
            ROOT / "scenes" / "single_test" / "single.net.xml",
            routes_path=ROOT / "scenes" / "single_test" / "single.rou.xml",
            cfg_path=ROOT / "scenes" / "single_test" / "single.sumocfg",
        )
        self.assertEqual(len(info["pairs"]), 1)
        self.assertEqual(len(info["entries"]), 1)
        self.assertEqual(len(info["exits"]), 1)
        self.assertEqual(info["entries"][0]["side"], "西")
        self.assertEqual(info["exits"][0]["side"], "东")
        self.assertEqual(info["default_vph"], 600.0)
        self.assertEqual(info["default_duration"], 600.0)

    def test_preview_rejects_unknown_edge(self):
        with self.assertRaises(self.si.ImportProblem):
            self.si.preview(
                ROOT / "scenes" / "single_test" / "single.net.xml",
                routes_path=ROOT / "bad_cases" / "bad_wrong_edge.rou.xml",
            )

    def test_register_and_unregister_roundtrip(self):
        """登记后 index.json 里是一条 type=imported 的记录，回滚后连目录都不留。"""
        try:
            self.si.build_imported_scene(
                ROOT / "scenes" / "single_test" / "single.net.xml",
                TMP_SCENE,
                "临时导入场景",
                routes_path=ROOT / "scenes" / "single_test" / "single.rou.xml",
                default_vph=600,
                default_duration=600,
            )
            entry = next((s for s in wb.load_scene_index() if s["id"] == TMP_SCENE), None)
            self.assertIsNotNone(entry, "登记后 index.json 里没有这条记录")
            self.assertEqual(entry["type"], "imported")
            self.assertTrue((ROOT / "scenes" / TMP_SCENE / "scene.json").is_file())
            meta = wb.load_scene_meta(TMP_SCENE)
            self.assertEqual(meta["entry_edges"][0]["side"], "西")
            self.assertEqual(meta["exit_edges"][0]["side"], "东")
        finally:
            self.si.unregister(TMP_SCENE)
        self.assertFalse((ROOT / "scenes" / TMP_SCENE).exists())
        self.assertNotIn(TMP_SCENE, {s["id"] for s in wb.load_scene_index()})

    def test_duplicate_scene_id_is_refused(self):
        with self.assertRaises(self.si.ImportProblem):
            self.si.build_imported_scene(
                ROOT / "scenes" / "single_test" / "single.net.xml",
                "single_test", "撞名", default_vph=600, default_duration=600,
            )


@unittest.skipUnless(_sumo_ready(), "本机没有 SUMO，跳过导入实跑")
class TestSceneImportRun(unittest.TestCase):
    """要真跑 SUMO 的部分：OD 连通性试算 + 与预设场景结果一致。"""

    def setUp(self):
        import scene_import

        self.si = scene_import
        self._index_path = ROOT / "scenes" / "index.json"
        self._index_backup = self._index_path.read_text(encoding="utf-8")

    def tearDown(self):
        self.si.unregister(TMP_SCENE)
        self._index_path.write_text(self._index_backup, encoding="utf-8")

    def test_verify_catches_unreachable_od(self):
        """single_test 的 B0A0 与 B1A1 之间没有连接，试算必须报出来。"""
        info = self.si.preview(
            ROOT / "scenes" / "single_test" / "single.net.xml",
            csv_path=ROOT / "tools" / "demand.example.csv",
        )
        scene = {"entry_edges": info["entries"], "exit_edges": info["exits"]}
        ok, pairs, msg = self.si.verify_od_pairs(
            ROOT / "scenes" / "single_test" / "single.net.xml", scene, 300, 300, 42,
        )
        self.assertFalse(ok, "连不通的 OD 竟然通过了试算")
        self.assertIn("duarouter", msg)

    def test_imported_scene_matches_preset_metrics(self):
        built = self.si.build_imported_scene(
            ROOT / "scenes" / "single_test" / "single.net.xml",
            TMP_SCENE,
            "导入自测",
            routes_path=ROOT / "scenes" / "single_test" / "single.rou.xml",
            default_vph=600,
            default_duration=600,
        )
        ok, pairs, msg = self.si.verify_od_pairs(
            ROOT / "scenes" / "single_test" / "single.net.xml", built["scene"], 600, 600, 42,
        )
        self.assertTrue(ok, msg)
        self.assertEqual(pairs, [("A0B0", "A1A0")])

        preset = wb.t5_service.run_once("single_test", vph=600, duration=600, seed=42)
        imported = wb.t5_service.run_once(TMP_SCENE, vph=600, duration=600, seed=42)
        self.assertEqual(
            preset["metrics"]["mean_speed_ms"]["value"],
            imported["metrics"]["mean_speed_ms"]["value"],
            "导入场景与预设场景同参数下均速必须一致，否则验收第 2 条不成立",
        )


# ---------------------------------------------------------------------------
# 10. 历史运行对比导出
# ---------------------------------------------------------------------------
class TestHistoryExport(unittest.TestCase):
    def test_history_csv_has_all_columns(self):
        from t5.export import COLUMNS

        rows = wb._history_rows()
        self.assertIsInstance(rows, list)
        if not rows:
            self.skipTest("runs/ 下还没有 result.json")
        data = wb._history_csv(rows)
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"), "CSV 应带 BOM，Excel 双击才不乱码")
        header = data.decode("utf-8-sig").splitlines()[0]
        self.assertEqual(header.split(","), COLUMNS)

    def test_history_rows_skip_broken_json(self):
        tmp = ROOT / "runs" / "_history_probe"
        tmp.mkdir(parents=True, exist_ok=True)
        (tmp / "result.json").write_text("{not json", encoding="utf-8")
        try:
            self.assertEqual(wb._history_rows(tmp), [])
        finally:
            (tmp / "result.json").unlink(missing_ok=True)
            tmp.rmdir()


# ---------------------------------------------------------------------------
# 11. 地图端场景白名单 / 导入页签
# ---------------------------------------------------------------------------
class TestLiveWhitelistAndImportTab(unittest.TestCase):
    def test_whitelist_comes_from_index(self):
        ids = {s["id"] for s in wb.load_scene_index()}
        self.assertTrue(ids.issubset(wb.live_supported_scenes()))

    def test_whitelist_env_override(self):
        import os

        old = os.environ.get("T3_LIVE_SCENES")
        os.environ["T3_LIVE_SCENES"] = "single_tls, single_test"
        try:
            self.assertEqual(wb.live_supported_scenes(), {"single_tls", "single_test"})
        finally:
            if old is None:
                os.environ.pop("T3_LIVE_SCENES", None)
            else:
                os.environ["T3_LIVE_SCENES"] = old

    def test_import_tab_renders_uploader(self):
        at = run_sidebar()
        self.assertEqual(at.radio(key="wb_source").value, "预设场景")
        at = at.radio(key="wb_source").set_value("从文件导入").run()
        self.assertEqual(list(at.exception), [])
        self.assertTrue(any("从文件导入" in str(m.value) for m in at.markdown))
        self.assertTrue(any("上传后会先解析" in str(i.value) for i in at.info))

    # ---- 页面「切场景」：必要时重跑 + 回放热切换 ----
    def test_apply_scene_skips_rerun_when_result_already_matches(self):
        """产物已经是这个场景就别再跑一遍：切回原场景要快。"""
        saved = (wb._result_scene_id, wb._live_reload, wb.t5_service.run_once)
        reloaded = []
        try:
            wb._result_scene_id = lambda: "single_tls"
            wb._live_reload = lambda run_dir: (reloaded.append(run_dir), (True, "回放已切到 single_tls"))[1]
            wb.t5_service.run_once = lambda *a, **k: self.fail("产物一致时不应重跑仿真")
            ok, msg = wb.apply_scene_to_replay("single_tls")
        finally:
            wb._result_scene_id, wb._live_reload, wb.t5_service.run_once = saved
        self.assertTrue(ok, msg)
        self.assertTrue(reloaded, "切场景必须让回放重载数据源")
        self.assertNotIn("重跑", msg)

    def test_apply_scene_reruns_when_result_is_another_scene(self):
        """runs/session_chat 里是别的场景时必须先重跑，否则画面和指标对不上。"""
        saved = (wb._result_scene_id, wb._live_reload, wb._scene_run_params,
                 wb._publish_t5_result, wb.t5_service.run_once)
        published = []
        fake = {"meta": {"scene_id": "cross_test"}, "metrics": {}}
        try:
            wb._result_scene_id = lambda: "single_tls"
            wb._scene_run_params = lambda sid, scene: {
                "mode": "vph", "vph": 600, "duration_s": 600, "seed": 42,
            }
            wb._live_reload = lambda run_dir: (True, "回放已切到 cross_test")
            wb._publish_t5_result = lambda result, comp, settings, note: published.append(settings)
            wb.t5_service.run_once = lambda *a, **k: fake
            ok, msg = wb.apply_scene_to_replay("cross_test")
        finally:
            (wb._result_scene_id, wb._live_reload, wb._scene_run_params,
             wb._publish_t5_result, wb.t5_service.run_once) = saved
        self.assertTrue(ok, msg)
        self.assertIn("重跑", msg)
        self.assertEqual(published[0]["scene"], "cross_test", "重跑结果要立刻发布给面板")
        self.assertEqual(published[0]["params"]["vph"], 600)

    def test_apply_scene_reports_reload_failure(self):
        """回放服务没起来时要说清原因，不能假装切成功。"""
        saved = (wb._result_scene_id, wb._live_reload)
        try:
            wb._result_scene_id = lambda: "single_tls"
            wb._live_reload = lambda run_dir: (False, "连不上回放服务")
            ok, msg = wb.apply_scene_to_replay("single_tls")
        finally:
            wb._result_scene_id, wb._live_reload = saved
        self.assertFalse(ok)
        self.assertIn("连不上", msg)


# ---------------------------------------------------------------------------
# 11. 场景标签格式与"当前选中场景"识别（回归）
# ---------------------------------------------------------------------------
SID_SCRIPT = f"""
import sys
sys.path.insert(0, {str(ROOT)!r})
import streamlit as st
import ui_workbench
st.write("SID=" + str(ui_workbench._selected_scene_id()))
"""


class TestSceneLabelContract(unittest.TestCase):
    """scene_label 的格式是跨模块契约，改一处漏一处就会出现"选中了却识别不到"。"""

    def test_imported_scene_gets_prefix(self):
        label = wb.scene_label({"id": "imp_x", "name": "我导入的", "type": "imported"})
        self.assertTrue(label.startswith("[导入] "), f"导入场景应带 [导入] 前缀：{label}")
        self.assertTrue(label.endswith("(imp_x)"), f"id 必须在结尾括号里（测试靠它定位）：{label}")

    def test_preset_scene_has_no_prefix(self):
        self.assertEqual(wb.scene_label({"id": "single_test", "name": "2x2 网格"}),
                         "2x2 网格  (single_test)")

    def _sid(self, label: str | None) -> str:
        at = AppTest.from_string(SID_SCRIPT, default_timeout=30)
        if label is not None:
            at.session_state["wb_scene_label"] = label
        at.run()
        text = " ".join(str(m.value) for m in at.markdown)
        return text.split("SID=")[-1].strip().split()[0]

    def test_selected_scene_id_accepts_imported_label(self):
        """回归：_selected_scene_id 曾手拼 '名称  (id)'，导入场景带 [导入] 前缀后返回 None，
        连带着实时面板的"切场景 / 一致性提示"整段失效。"""
        import scene_import

        index_path = ROOT / "scenes" / "index.json"
        index_backup = index_path.read_text(encoding="utf-8")
        try:
            scene_import.build_imported_scene(
                ROOT / "scenes" / "single_test" / "single.net.xml",
                TMP_SCENE, "临时导入场景",
                routes_path=ROOT / "scenes" / "single_test" / "single.rou.xml",
                default_vph=600, default_duration=600,
            )
            entry = next(s for s in wb.load_scene_index() if s["id"] == TMP_SCENE)
            label = wb.scene_label(entry)
            self.assertTrue(label.startswith("[导入] "), f"导入场景应带前缀：{label}")
            self.assertEqual(self._sid(label), TMP_SCENE,
                             "选中导入场景时应能识别出 id，否则实时面板会当成没选场景")
        finally:
            scene_import.unregister(TMP_SCENE)
            # 登记会改 updated_at；写回原样，别让跑测试弄脏仓库
            index_path.write_text(index_backup, encoding="utf-8")

    def test_selected_scene_id_handles_empty(self):
        self.assertEqual(self._sid(None), "None")


class TestReplaySource(unittest.TestCase):
    """P0-2 同源回放：轨迹/信号读取、状态机、与 result.json 对齐。

    这组用例守的是「地图和指标必须是同一次仿真」这条验收线：
    画面数据只能来自 T5 产物目录里的 fcd.xml，指标只能来自同一目录的 result.json。
    """

    FCD = """<?xml version="1.0" encoding="UTF-8"?>
<fcd-export>
    <timestep time="0.00">
        <vehicle id="v1" x="1.0" y="2.0" angle="90.0" speed="5.5" lane="a_0" pos="1"/>
    </timestep>
    <timestep time="1.00"/>
    <timestep time="2.00">
        <vehicle id="v2" x="3.0" y="4.0" angle="180.0" speed="7.0" lane="b_0" pos="2"/>
        <vehicle id="v3" x="5.0" y="6.0" angle="0.0" speed="9.0" lane="b_0" pos="3"/>
    </timestep>
</fcd-export>
"""

    TLS = """<?xml version="1.0" encoding="UTF-8"?>
<tlsStates>
    <tlsState time="0.00" id="A0" programID="actuated" phase="0" state="GGGggrrrrr"/>
    <tlsState time="2.00" id="A0" programID="actuated" phase="2" state="rrrrrGGGgg"/>
</tlsStates>
"""

    RESULT = {
        "meta": {"scene_id": "single_tls", "params": {"vph": 600, "strategy": "actuated"}},
        "metrics": {"mean_speed_ms": {"value": 11.0946}, "vehicles_inserted": 100},
    }

    def setUp(self):
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self._copy_net(self.dir)

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def _copy_net(target: Path) -> None:
        import shutil

        shutil.copy2(ROOT / "scenes" / TLS_SCENE / "net.net.xml", target / "net.net.xml")

    def _make_run_dir(self) -> Path:
        (self.dir / "fcd.xml").write_text(self.FCD, encoding="utf-8")
        (self.dir / "tls_states.xml").write_text(self.TLS, encoding="utf-8")
        (self.dir / "result.json").write_text(
            json.dumps(self.RESULT, ensure_ascii=False), encoding="utf-8"
        )
        return self.dir

    @staticmethod
    def _worker(run_dir: Path):
        import argparse

        import t3_replay_server as rp

        return rp.ReplayWorker(
            argparse.Namespace(run_dir=str(run_dir), frame_interval=0.001, loop=True)
        )

    # ---- 读取 ----
    def test_geometry_from_net_without_traci(self):
        """不启 SUMO、不连 TraCI 也要能给出车道几何。"""
        import t3_replay_server as rp

        geo = rp.load_scene_geometry(ROOT / "scenes" / TLS_SCENE / "net.net.xml")
        # 只统计外部车道，":" 开头的路口内部连接段不计入实际车道数
        self.assertEqual(
            geo["lane_count"],
            sum(1 for lid in geo["lanes"] if not lid.startswith(":")),
        )
        self.assertGreater(geo["lane_count"], 0)
        self.assertLess(geo["lane_count"], len(geo["lanes"]))
        self.assertIn("A0", geo["traffic_light_ids"])
        self.assertEqual(geo["source"], "replay:fcd")
        self.assertLess(geo["bounds"]["min_x"], geo["bounds"]["max_x"])
        lane = next(iter(geo["lanes"].values()))
        self.assertGreaterEqual(len(lane["shape"]), 2, "车道至少要两个点才能画")

    def test_frames_carry_frontend_fields(self):
        """帧里的字段必须和 types.ts 的 Vehicle 完全对上。"""
        worker = self._worker(self._make_run_dir())
        worker.load()
        frame = worker.snapshot()
        self.assertEqual(frame["status"], "ready")
        self.assertEqual(frame["time_s"], 0.0)
        self.assertEqual(frame["vehicle_count"], 1)
        veh = frame["vehicles"][0]
        self.assertEqual(set(veh), {"id", "x", "y", "speed_ms", "angle_deg"})
        self.assertEqual(veh["speed_ms"], 5.5)
        self.assertEqual(frame["current_mean_speed_ms"], 5.5)

    def test_traffic_light_state_follows_time(self):
        worker = self._worker(self._make_run_dir())
        worker.load()
        self.assertEqual(worker.snapshot()["traffic_lights"][0]["phase"], 0)
        worker.seek(2.0)
        self.assertEqual(worker.snapshot()["traffic_lights"][0]["phase"], 2)

    def test_summary_reads_same_directory_result(self):
        """同源的证据：画面帧数来自 fcd，指标来自同目录 result.json。"""
        worker = self._worker(self._make_run_dir())
        worker.load()
        info = worker.summary()
        self.assertEqual(info["frames"], 3)
        self.assertEqual(info["scene_id"], "single_tls")
        self.assertEqual(info["metrics_mean_speed_ms"], 11.0946)
        self.assertEqual(info["metrics_vehicles_inserted"], 100)
        self.assertTrue(info["has_traffic_lights"])

    def test_no_tls_file_is_not_an_error(self):
        """无信号场景没有 tls_states.xml，回放照常进行。"""
        (self.dir / "fcd.xml").write_text(self.FCD, encoding="utf-8")
        worker = self._worker(self.dir)
        worker.load()
        self.assertEqual(worker.snapshot()["traffic_lights"], [])

    def test_missing_fcd_tells_user_how_to_produce_it(self):
        worker = self._worker(self.dir)
        with self.assertRaises(FileNotFoundError) as ctx:
            worker.load()
        message = str(ctx.exception)
        self.assertIn("fcd.xml", message)
        self.assertIn("t5.service", message, "报错要直接给出生成轨迹的命令")

    # ---- 控制 ----
    def test_control_state_machine(self):
        worker = self._worker(self._make_run_dir())
        worker.load()
        self.assertEqual(worker.snapshot()["status"], "ready")
        self.assertEqual(worker.control("start")["status"], "running")
        self.assertEqual(worker.control("pause")["status"], "paused")
        self.assertEqual(worker.control("resume")["status"], "running")
        self.assertEqual(worker.control("stop")["status"], "stopped")
        # 回放可重播：t3_live_server 停掉后必须重启进程，这里不用
        self.assertEqual(worker.control("start")["status"], "running")
        with self.assertRaises(ValueError):
            worker.control("rewind")

    def test_seek_clamps_to_available_frames(self):
        worker = self._worker(self._make_run_dir())
        worker.load()
        self.assertEqual(worker.seek(-5)["time_s"], 0.0)
        self.assertEqual(worker.seek(999)["time_s"], 2.0)
        self.assertEqual(worker.seek(1.4)["time_s"], 1.0)

    # ---- 页面切场景（热切换数据源）----
    def test_reload_switches_source_without_restart(self):
        """切场景不能要求重启服务：换目录后帧、场景、指标都跟着换，并回到待播。"""
        import t3_replay_server as rp

        first = self._make_run_dir()
        worker = self._worker(first)
        worker.load()
        self.assertEqual(worker.summary()["scene_id"], "single_tls")

        second = self.dir / "second"
        second.mkdir()
        self._copy_net(second)
        (second / "fcd.xml").write_text(self.FCD, encoding="utf-8")
        (second / "result.json").write_text(
            json.dumps({"meta": {"scene_id": "twin_junction"},
                        "metrics": {"mean_speed_ms": {"value": 8.0462},
                                    "vehicles_inserted": 300}}, ensure_ascii=False),
            encoding="utf-8",
        )

        info = worker.reload(second)
        self.assertEqual(info["scene_id"], "twin_junction")
        self.assertEqual(info["frames"], 3)
        self.assertEqual(info["metrics_mean_speed_ms"], 8.0462)
        frame = worker.snapshot()
        self.assertEqual(frame["scene_id"], "twin_junction")
        self.assertEqual(frame["status"], "ready", "切完要等用户点「从头播」，不能自己跑")
        self.assertEqual(frame["time_s"], 0.0, "换数据源必须把播放位置归零")

        # 切回去也要能切（验收现场来回演示）
        self.assertEqual(worker.reload(first)["scene_id"], "single_tls")
        self.assertEqual(worker.summary()["metrics_vehicles_inserted"], 100)

    def test_reload_failure_keeps_previous_source(self):
        """切到坏目录时只报错，不能把正在播的数据源清空。"""
        worker = self._worker(self._make_run_dir())
        worker.load()
        with self.assertRaises(FileNotFoundError):
            worker.reload(self.dir / "not_a_run")
        self.assertEqual(worker.snapshot()["scene_id"], "single_tls")
        self.assertEqual(worker.summary()["frames"], 3)

    def test_safe_run_dir_rejects_paths_outside_repo(self):
        """接口能按路径读文件，必须挡掉仓库外的路径。"""
        import t3_replay_server as rp

        self.assertEqual(rp.safe_run_dir("runs/session_chat"),
                         (ROOT / "runs" / "session_chat").resolve())
        with self.assertRaises(ValueError):
            rp.safe_run_dir("C:/Windows")
        with self.assertRaises(ValueError):
            rp.safe_run_dir("../")

    @unittest.skipUnless(
        (ROOT / "runs" / "session_chat" / "fcd.xml").is_file()
        and any((ROOT / "runs" / "session_chat").glob("*.net.xml")),
        "本地还没有 T5 产物，跳过实跑回放用例",
    )
    def test_real_run_dir_is_consistent(self):
        """真实产物：帧数和 result.json 的时长一致，指标可读。"""
        worker = self._worker(ROOT / "runs" / "session_chat")
        worker.load()
        info = worker.summary()
        self.assertGreater(info["frames"], 10)
        self.assertIsNotNone(info["metrics_mean_speed_ms"])
        frame = worker.snapshot()
        self.assertEqual(frame["scene_id"], info["scene_id"])
        for veh in frame["vehicles"]:
            self.assertEqual(set(veh), {"id", "x", "y", "speed_ms", "angle_deg"})


class TestReplayMultiMount(unittest.TestCase):
    """同端口多数据源（云端部署前置）：前缀路由 + 挂载点数据源锁定。

    部署环境通常只给一个端口，并排对比的两路回放必须改成
    「同端口不同路径」（--mount /left=... --mount /right=...）。
    这组用例守两条线：前缀路由互不串台、挂载点的数据源不许被请求换掉。
    """

    FCD = TestReplaySource.FCD
    TLS = TestReplaySource.TLS

    def setUp(self):
        import argparse
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self._results = {}
        self._workers = {}
        self.args = argparse.Namespace(
            run_dir="runs/session_chat", frame_interval=0.001, loop=True
        )
        for prefix, strategy, speed in (
            ("/left", "actuated", 11.0946),
            ("/right", "static", 8.8763),
        ):
            run_dir = base / strategy
            run_dir.mkdir()
            shutil_copy_net = ROOT / "scenes" / TLS_SCENE / "net.net.xml"
            (run_dir / "net.net.xml").write_bytes(shutil_copy_net.read_bytes())
            (run_dir / "fcd.xml").write_text(self.FCD, encoding="utf-8")
            (run_dir / "tls_states.xml").write_text(self.TLS, encoding="utf-8")
            result = {
                "meta": {"scene_id": strategy, "params": {"strategy": strategy}},
                "metrics": {"mean_speed_ms": {"value": speed}, "vehicles_inserted": 100},
            }
            (run_dir / "result.json").write_text(
                json.dumps(result, ensure_ascii=False), encoding="utf-8"
            )
            self._results[prefix] = (strategy, speed)

        import t3_replay_server as rp

        self.rp = rp
        routes: dict[str, rp.ReplayWorker] = {}
        for prefix, (strategy, _speed) in self._results.items():
            worker = rp.ReplayWorker(self.args, locked=True)
            worker.load(base / strategy)
            routes[prefix] = worker
        self.routes = routes

        from http.server import ThreadingHTTPServer

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), rp.build_handler(routes))
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.addCleanup(self._server.server_close)
        self.port = self._server.server_address[1]

    def tearDown(self):
        self._tmp.cleanup()

    def _get(self, path: str) -> tuple[int, dict]:
        import urllib.request

        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_prefix_routes_to_separate_strategies(self):
        """/left、/right 各自命中自己的策略与指标，互不串台。"""
        for prefix, (strategy, speed) in self._results.items():
            status, data = self._get(f"{prefix}/api/health")
            self.assertEqual(status, 200)
            self.assertEqual(data["replay"]["scene_id"], strategy)
            self.assertEqual(data["replay"]["metrics_mean_speed_ms"], speed)

    def test_mounted_worker_locks_run_dir(self):
        """挂载点的数据源锁定：带 run_dir 的换源请求必须 403。"""
        status, data = self._get(
            "/left/api/replay?run_dir=" + urllib.parse.quote(str(self.routes["/right"].run_dir))
        )
        self.assertEqual(status, 403)
        self.assertFalse(data["ok"])
        # 锁定失败后左路数据源不能被换掉
        _, data = self._get("/left/api/health")
        self.assertEqual(data["replay"]["scene_id"], "actuated")

    def test_bare_health_summarizes_mounts(self):
        """裸 /api/health 在挂载模式下汇总各路状态，供演示页探测。"""
        status, data = self._get("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(set(data["mounts"]), {"/left", "/right"})
        self.assertEqual(data["mounts"]["/right"]["scene_id"], "static")

    def test_normalize_prefix(self):
        self.assertEqual(self.rp._normalize_prefix("left"), "/left")
        self.assertEqual(self.rp._normalize_prefix("/left/"), "/left")
        self.assertEqual(self.rp._normalize_prefix("/"), "/")


class TestServeDemoAssembly(unittest.TestCase):
    """A 版演示装配（serve_demo.py）：数据目录发现、挂载计划、下载安全。"""

    def _build_data_dir(self) -> Path:
        import tempfile

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        for strategy in ("actuated", "static"):
            run_dir = base / strategy
            run_dir.mkdir()
            (run_dir / "fcd.xml").write_text(TestReplaySource.FCD, encoding="utf-8")
            (run_dir / "result.json").write_text("{}", encoding="utf-8")
        (base / "compare.json").write_text(
            json.dumps({"schema_version": 1, "rows": []}), encoding="utf-8"
        )
        return base

    def test_discover_mounts_prefers_contract_names(self):
        import serve_demo as sd

        data = self._build_data_dir()
        mounts = sd.discover_mounts(data)
        by_prefix = dict(mounts)
        self.assertEqual(by_prefix["/left"].name, "actuated")
        self.assertEqual(by_prefix["/right"].name, "static")

    def test_resolve_data_dir_falls_back_to_snapshot(self):
        import serve_demo as sd

        data = self._build_data_dir()
        resolved, note = sd.resolve_data_dir(data)
        self.assertEqual(resolved, data)
        self.assertEqual(note, "")
        # 真跑产物缺失时回退仓库内置快照（把默认真跑目录指向不存在的路径）
        saved = sd.DEFAULT_DATA_DIR
        sd.DEFAULT_DATA_DIR = Path("runs/_definitely_missing_compare")
        try:
            resolved, note = sd.resolve_data_dir(Path("runs/_definitely_missing_compare"))
            self.assertEqual(resolved, sd.FALLBACK_DATA_DIR)
            self.assertIn("快照", note)
        finally:
            sd.DEFAULT_DATA_DIR = saved

    def test_data_download_blocks_traversal_and_binary(self):
        import serve_demo as sd

        data = self._build_data_dir()
        site = sd.DemoSite(data, None, [(" /left", data / "actuated")])
        self.assertIsNotNone(site.safe_data_file("compare.json"))
        self.assertIsNotNone(site.safe_data_file("actuated/result.json"))
        self.assertIsNone(site.safe_data_file("../local_env.bat"), "路径穿越必须被拒")
        self.assertIsNone(site.safe_data_file("actuated/fcd.exe"), "非白名单后缀必须被拒")

    def test_series_snapshot_loads_from_demo(self):
        """内置快照必须能被发现：曲线 + 逐点数据 + 结论都在。"""
        import serve_demo as sd

        doc, svg, d = sd.load_series_snapshot()
        self.assertIsNotNone(doc, "demo/series 内置快照应存在")
        self.assertIsNotNone(d)
        self.assertGreaterEqual(len(doc["rows"]), 2)
        self.assertTrue(svg)

    def test_series_section_shows_chart_table_and_conclusion(self):
        """A 版首页含多轮区块：曲线、逐点表、完整结论、下载；SVG 截断文字不重复。"""
        import serve_demo as sd

        doc, svg, _ = sd.load_series_snapshot()
        html = sd.render_series_html(doc, svg)
        page = sd.render_index([], "", html)
        self.assertIn("series-chart", page)
        self.assertIn("<th>平均等待</th>", page)
        self.assertIn("未观察到持续加速的饱和拐点", page)  # finding 完整
        self.assertIn("以上结论基于：场景 single_tls", page)  # boundary 完整
        self.assertIn("/data/series.json", page)
        self.assertNotIn("__SERIES_SECTION__", page)
        self.assertNotIn("结论：平均等待随流量由", page)  # SVG 里那段截断文字已去掉

    def test_series_section_absent_when_no_snapshot(self):
        """没有快照时整块不渲染，首页其它部分不受影响。"""
        import serve_demo as sd

        page = sd.render_index([], "", "")
        self.assertNotIn("多轮流量实验", page)
        self.assertNotIn("__SERIES_SECTION__", page)

    def test_series_download_whitelists_only_series_json(self):
        """多轮下载只允许 series.json，且目录必须来自快照，拒绝穿越。"""
        import serve_demo as sd

        data = self._build_data_dir()
        snap = ROOT / "demo" / "series"
        real = next(snap.glob("series_*"), None)
        site = sd.DemoSite(data, None, [], series_dir=real if real else None)
        if real:
            self.assertIsNotNone(site.safe_series_file("series.json"))
        self.assertIsNone(site.safe_series_file("../compare.json"))
        self.assertIsNone(site.safe_series_file("fcd.xml"))


class TestDemandGuard(unittest.TestCase):
    """对话链路的车流参数兜底：模型漏参/算错时按用户原话纠正。"""

    def test_parses_common_chinese_and_english_units(self):
        from agent.agent_mcp import demand_from_text

        cases = {
            "车流改成 300 辆/小时，仿真 600 秒": 300,
            "把流量设成 1200 vph": 1200,
            "600 veh/h, run 600s": 600,
            "每小时 900 辆": 900,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(demand_from_text(text), expected)

    def test_duration_only_text_returns_none(self):
        """"仿真 600 秒"里的 600 是时长，不能被当成车流。"""
        from agent.agent_mcp import demand_from_text

        self.assertIsNone(demand_from_text("仿真 600 秒"))
        self.assertIsNone(demand_from_text("帮我建一个环岛场景"))
        self.assertIsNone(demand_from_text(""))

    def test_planner_schema_has_no_silent_flow_default(self):
        """BUILD_ROUTES 的 flows 不能再带 800 默认值，否则模型会省略参数。"""
        from agent.llm_planner import ALLOWED_ACTIONS

        flows = ALLOWED_ACTIONS["BUILD_ROUTES"]["properties"]["flows"]
        self.assertNotIn("default", flows)

    def test_source_prefers_user_wording_even_when_model_agrees(self):
        """模型给的数与原话一致时，来源仍记"用户原话"。

        实机踩过：原话 300、模型也传 300，面板写成"车流来源 模型参数"，
        演示时被问"这个 300 是谁定的"就答不上来了。数字是谁定的，来源就写谁。
        """
        from agent.agent_mcp import resolve_demand

        cases = [
            (300, "车流改成 300 辆/小时，仿真 300 秒", 300, "用户原话"),
            (None, "车流改成 300 辆/小时", 300, "用户原话"),
            (800, "车流改成 300 辆/小时", 300, "用户原话（覆盖模型参数）"),
            (450, "帮我跑一下这个场景", 450, "模型参数"),
            (None, "帮我跑一下这个场景", 800, "默认值 800"),
        ]
        for explicit, goal, want_vph, want_src in cases:
            with self.subTest(goal=goal, explicit=explicit):
                vph, src = resolve_demand(explicit, goal)
                self.assertEqual(vph, want_vph)
                self.assertEqual(src, want_src)


class TestChatUnify(unittest.TestCase):
    """对话跑完写统一出口：只翻译本次产物，不重跑仿真。"""

    @staticmethod
    def _write_run_dir(base: Path, *, with_tripinfo: bool = True) -> Path:
        (base / "sim.sumocfg").write_text(
            "<?xml version='1.0' encoding='utf-8'?>\n<configuration>\n"
            "  <time><begin value=\"0\"/><end value=\"300\"/></time>\n"
            "</configuration>\n",
            encoding="utf-8",
        )
        if with_tripinfo:
            (base / "tripinfo.xml").write_text(
                "<?xml version='1.0' encoding='utf-8'?>\n<tripinfos>\n"
                '  <tripinfo id="v1" depart="0" arrival="30" duration="30" '
                'routeLength="300" waitingTime="2" timeLoss="4" speed="10" '
                'devices="vehroute" vType="car"/>\n'
                '  <tripinfo id="v2" depart="0" arrival="24" duration="24" '
                'routeLength="300" waitingTime="0" timeLoss="1" speed="12.5" '
                'devices="vehroute" vType="car"/>\n'
                "</tripinfos>\n",
                encoding="utf-8",
            )
        (base / "fcd.xml").write_text(
            "<?xml version='1.0' encoding='utf-8'?>\n<fcd-export>\n"
            '  <timestep time="0.00"/>\n  <timestep time="1.00"/>\n</fcd-export>\n',
            encoding="utf-8",
        )
        return base

    def test_export_writes_same_source_result(self):
        """result.json 的数字必须来自这次 tripinfo：ΣrouteLength / Σduration。"""
        import tempfile

        from t5 import unify

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = self._write_run_dir(Path(tmp))
            info = unify.export(run_dir, scene_id="single_tls", vph=300, demand_source="用户原话")

            saved = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
            self.assertAlmostEqual(saved["metrics"]["mean_speed_ms"]["value"], 600 / 54, places=4)
            self.assertEqual(saved["meta"]["source"], "chat")
            self.assertEqual(saved["meta"]["params"]["vph"], 300)
            self.assertEqual(saved["meta"]["params"]["demand_source"], "用户原话")
            # 时长从 cfg 的 end 读，不靠模型口头数字
            self.assertEqual(saved["meta"]["params"]["duration_s"], 300.0)
            self.assertEqual(saved["metrics"]["vehicles_completed"], 2)
            self.assertTrue(info["map_ready"])

    def test_export_refuses_when_no_simulation_ran(self):
        import tempfile

        from t5 import unify

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = self._write_run_dir(Path(tmp), with_tripinfo=False)
            with self.assertRaises(unify.UnifyError):
                unify.export(run_dir)
            self.assertFalse((run_dir / "result.json").exists())

    def test_artifacts_flag_reports_missing_map_data(self):
        import tempfile

        from t5 import unify

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = self._write_run_dir(Path(tmp))
            (run_dir / "fcd.xml").unlink()
            info = unify.export(run_dir)
            self.assertFalse(info["map_ready"])
            self.assertFalse(info["result"]["meta"]["artifacts"]["fcd"])

    def test_duration_from_text_does_not_eat_demand(self):
        """"300 辆/小时，仿真 600 秒"：流量和时长必须是两个数。"""
        from agent.agent_mcp import demand_from_text, duration_from_text

        text = "单路口场景，车流改成 300 辆/小时，仿真 600 秒"
        self.assertEqual(demand_from_text(text), 300)
        self.assertEqual(duration_from_text(text), 600)
        self.assertIsNone(duration_from_text("帮我建一个环岛场景"))

    def test_sumocfg_exports_fcd_and_tls_states(self):
        """对话链路的 cfg 也要导出地图要的两样，否则跑完只有数字没有画面。"""
        try:
            sys.path.insert(0, str(ROOT / "providers"))
            import provider_sumo_builder as psb
        except Exception as exc:  # noqa: BLE001 - 依赖缺失就跳过，不让测试环境背锅
            self.skipTest(f"provider 不可导入: {exc}")

        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            net = out / "net.net.xml"
            net.write_text("<net/>", encoding="utf-8")
            rou = out / "routes.rou.xml"
            rou.write_text("<routes/>", encoding="utf-8")
            res = psb.write_sumocfg.fn(
                net=str(net),
                routes=str(rou),
                options={"out_dir": str(out), "tls_ids": ["A0"], "end": 300},
            )
            cfg = Path(res["cfg"]).read_text(encoding="utf-8")
            additional = Path(res["additional"]).read_text(encoding="utf-8")
            self.assertIn("fcd-output", cfg)
            self.assertIn("summary-output", cfg)
            self.assertIn('end value="300"', cfg)
            self.assertIn("SaveTLSStates", additional)
            self.assertIn('source="A0"', additional)

    def test_scene_cfg_copy_keeps_scene_readonly_and_honours_duration(self):
        """加载场景后：场景包不被改写，运行目录的 cfg 补上 fcd 并听用户的时长。"""
        import shutil
        import tempfile

        from agent.agent_mcp import ChatSUMOAgentMCP
        from agent.state import AgentState

        src = ROOT / "scenes" / "single_tls"
        if not (src / "sim.sumocfg").is_file():
            self.skipTest("缺少 single_tls 场景包")

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            scene_cfg = Path(tmp) / "scene_copy.sumocfg"
            shutil.copy2(src / "sim.sumocfg", scene_cfg)
            before = scene_cfg.read_text(encoding="utf-8")

            state = AgentState.create(goal="仿真 300 秒，车流 300 辆/小时", workspace=str(work))
            agent = ChatSUMOAgentMCP(mcp=None)
            target = agent._copy_scene_cfg(
                str(scene_cfg), str(src / "net.net.xml"), str(src / "routes.rou.xml"), state
            )

            self.assertEqual(scene_cfg.read_text(encoding="utf-8"), before, "场景包被就地改写了")
            cfg = Path(target).read_text(encoding="utf-8")
            self.assertIn('end value="300"', cfg)
            self.assertIn("fcd-output", cfg)
            self.assertIn("tls_dump.add.xml", cfg)
            # 信号状态导出挂在 additional 文件里，不是内联在 cfg 里
            self.assertIn("SaveTLSStates", (work / "tls_dump.add.xml").read_text(encoding="utf-8"))
            self.assertEqual(state.context.get("duration_s"), 300.0)


class TestSceneAnchor(unittest.TestCase):
    """说"单路口场景"却生成一张网格路网——这是被实测抓到的坑。"""

    def test_matches_known_scene_names(self):
        from agent.scene_anchor import match_scene

        cases = {
            "单路口场景，车流300辆每小时，仿真600秒": "single_tls",
            "单路口场景，车流改成 300 辆/小时，仿真 300 秒": "single_tls",
            "用双路口那个场景跑 600 秒": "twin_junction",
            "换成 3x3 网格场景": "preset_grid3x3",
            "跑一下 single_test": "single_test",
        }
        for text, expected in cases.items():
            hit = match_scene(text)
            self.assertIsNotNone(hit, text)
            self.assertEqual(hit[0], expected, text)

    def test_ignores_plain_demand_edits(self):
        from agent.scene_anchor import match_scene

        self.assertIsNone(match_scene("把车流改成 300 辆每小时"))
        # 用户要新建一张网时不能被当成"要用预设场景"
        self.assertIsNone(match_scene("生成一个 2x2 网格的路网"))
        self.assertIsNone(match_scene("生成一个 3x3 的路网"))

    def test_aliases_are_derived_from_scene_index(self):
        """匹配词从 scenes/index.json 的 name 派生，不是手写表。"""
        from agent.scene_anchor import _load_aliases, match_scene

        aliases = _load_aliases()
        self.assertIn("单路口", aliases["single_tls"])
        self.assertIn("双路口", aliases["twin_junction"])
        self.assertIn("3x3", aliases["preset_grid3x3"])
        # 「十字路口」在库里指 cross_test，不能被挂到 single_tls 上
        self.assertIn("十字路口", aliases["cross_test"])
        self.assertNotIn("十字路口", aliases["single_tls"])
        self.assertEqual(match_scene("十字路口场景跑600秒")[0], "cross_test")

    def test_rejects_scene_id_not_in_index(self):
        """模型编出来的 scene_id 不能进执行层。"""
        from agent.llm_planner import _known_scene_ids, _resolve_scene_id

        self.assertIn("single_tls", _known_scene_ids())
        self.assertEqual(_resolve_scene_id("SINGLE_TLS"), "single_tls")
        self.assertEqual(_resolve_scene_id(" single_tls "), "single_tls")
        self.assertIsNone(_resolve_scene_id("single_tls_4way"))
        self.assertIsNone(_resolve_scene_id("single_test_2x2"))

    def test_rewrites_build_net_to_load_scene(self):
        from agent.agent_mcp import ChatSUMOAgentMCP
        from agent.state import AgentState

        with tempfile.TemporaryDirectory() as tmp:
            state = AgentState.create(
                goal="单路口场景，车流300辆每小时，仿真600秒", workspace=tmp
            )
            agent = ChatSUMOAgentMCP(mcp=None)
            action, params, reason = agent._anchor_scene("BUILD_NET", {}, state)
            self.assertEqual(action, "LOAD_SCENE")
            self.assertEqual(params.get("scene_id"), "single_tls")
            self.assertEqual(params.get("vph"), 300, "原话里的流量要一起带过去")
            self.assertIn("单路口", reason)

    def test_step_loads_single_tls_and_applies_vph(self):
        """端到端：整条 step 链路走下来，第一步必须是 LOAD_SCENE 而不是建网。"""
        import asyncio
        import re

        try:
            sys.path.insert(0, str(ROOT / "providers"))
            import provider_sumo_builder as psb
            import provider_traffic_generator as ptg
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"provider 不可导入: {exc}")
        if not _sumo_ready():
            self.skipTest("本机没有 SUMO")

        from agent.agent_mcp import ChatSUMOAgentMCP
        from agent.state import AgentState

        class Uplink:
            async def call(self, name, args, timeout=None):
                tools = {
                    "build_routes_random": ptg.build_routes_random.fn,
                    "write_sumocfg": psb.write_sumocfg.fn,
                }
                return tools[name](**args)

        with tempfile.TemporaryDirectory() as tmp:
            state = AgentState.create(
                goal="单路口场景，车流300辆每小时，仿真600秒", workspace=tmp
            )
            agent = ChatSUMOAgentMCP(Uplink(), llm=None)
            asyncio.run(agent.step(state))

            self.assertEqual(state.history[-1].action, "LOAD_SCENE")
            net = Path(state.artifacts.net or "")
            self.assertTrue(net.is_file(), net)
            self.assertEqual(
                len(re.findall(r"<junction ", net.read_text(encoding="utf-8"))), 13,
                "加载到的不是 single_tls（13 个 junction）",
            )
            cfg = Path(state.artifacts.cfg or "").read_text(encoding="utf-8")
            self.assertIn('end value="600"', cfg)
            self.assertEqual((state.context.get("demand") or {}).get("vph"), 300)
            # 重建车流重写了 cfg，场景的信号策略必须原样带回去：
            # 挤掉它 SUMO 就退回路网内嵌的出厂 static，数字上完全看不出来
            self.assertIn("tls_actuated.add.xml", cfg, "重建 cfg 后场景信号策略丢了")
            self.assertEqual(state.context.get("strategy"), "actuated")

    def test_write_sumocfg_carries_extra_additional_files(self):
        """write_sumocfg 必须支持 additional_files：它是整份重写 cfg 的唯一入口。"""
        import tempfile

        try:
            sys.path.insert(0, str(ROOT / "providers"))
            import provider_sumo_builder as psb
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"provider 不可导入: {exc}")

        src = ROOT / "scenes" / "single_tls" / "tls_actuated.add.xml"
        if not src.is_file():
            self.skipTest("缺少 single_tls 场景包")

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            net = out / "net.net.xml"
            rou = out / "routes.rou.xml"
            net.write_text("<net/>", encoding="utf-8")
            rou.write_text("<routes/>", encoding="utf-8")
            res = psb.write_sumocfg.fn(
                net=str(net),
                routes=str(rou),
                options={
                    "out_dir": str(out),
                    "additional_files": [str(src)],
                },
            )
            cfg = Path(res["cfg"]).read_text(encoding="utf-8")
            self.assertIn("tls_actuated.add.xml", cfg)
            # 不传时行为不变：只有自己生成的 edge_data
            res2 = psb.write_sumocfg.fn(
                net=str(net),
                routes=str(rou),
                options={"out_dir": str(out)},
            )
            cfg2 = Path(res2["cfg"]).read_text(encoding="utf-8")
            self.assertNotIn("tls_actuated.add.xml", cfg2)

    def test_leaves_build_net_alone_when_new_net_wanted(self):
        from agent.agent_mcp import ChatSUMOAgentMCP
        from agent.state import AgentState

        with tempfile.TemporaryDirectory() as tmp:
            state = AgentState.create(goal="生成一个 2x2 网格的路网", workspace=tmp)
            agent = ChatSUMOAgentMCP(mcp=None)
            action, _, reason = agent._anchor_scene("BUILD_NET", {}, state)
            self.assertEqual(action, "BUILD_NET")
            self.assertEqual(reason, "")

    def test_does_not_reload_when_net_exists(self):
        from agent.agent_mcp import ChatSUMOAgentMCP
        from agent.state import AgentState

        with tempfile.TemporaryDirectory() as tmp:
            state = AgentState.create(goal="单路口场景跑 600 秒", workspace=tmp)
            state.artifacts.net = str(Path(tmp) / "already.net.xml")
            agent = ChatSUMOAgentMCP(mcp=None)
            action, _, _ = agent._anchor_scene("BUILD_NET", {}, state)
            self.assertEqual(action, "BUILD_NET")


class TestDemoBootstrap(unittest.TestCase):
    """克隆后第一次启动：runs/ 是空的，得把 demo/session_chat 放进去才有数看。"""

    def test_bootstraps_empty_run_dir(self):
        import bootstrap_demo as bd

        demo = ROOT / "demo" / "session_chat"
        if not (demo / "result.json").is_file():
            self.skipTest("仓库里没有内置演示产物")

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "session_chat"
            did, msg = bd.bootstrap(run_dir, demo)
            self.assertTrue(did, msg)

            data = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(data["meta"]["scene_id"], "single_tls")
            self.assertGreater(data["metrics"]["vehicles_completed"], 0)
            # 地图与指标同源的三个文件都要在
            for name in ("fcd.xml", "tls_states.xml", "tripinfo.xml", "net.net.xml"):
                self.assertTrue((run_dir / name).is_file(), f"缺 {name}")
            # 绝对路径必须改成本机的，否则换台电脑指向的是生成者的目录
            for key, value in data["artifacts"].items():
                self.assertTrue(Path(value).is_absolute(), key)
                self.assertTrue(Path(value).is_file(), f"{key} 路径失效：{value}")
                self.assertEqual(Path(value).resolve().parent, run_dir.resolve(), key)

    def test_keeps_existing_result(self):
        import bootstrap_demo as bd

        demo = ROOT / "demo" / "session_chat"
        if not (demo / "result.json").is_file():
            self.skipTest("仓库里没有内置演示产物")

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "session_chat"
            run_dir.mkdir()
            mine = run_dir / "result.json"
            mine.write_text('{"meta": {"scene_id": "my_own_run"}}', encoding="utf-8")

            did, msg = bd.bootstrap(run_dir, demo)
            self.assertFalse(did, "已有结果时不该覆盖")
            self.assertIn("已有结果", msg)
            self.assertIn("my_own_run", mine.read_text(encoding="utf-8"))

    def test_bootstraps_compare_snapshot(self):
        """对比页面的样例数据也要能落地：compare.json + 每个策略一整套。"""
        import bootstrap_demo as bd

        demo = ROOT / "demo" / "compare"
        if not (demo / "compare.json").is_file():
            self.skipTest("仓库里没有对比演示数据")

        with tempfile.TemporaryDirectory() as tmp:
            compare_dir = Path(tmp) / "compare"
            did, msg = bd.bootstrap_compare(compare_dir, demo)
            self.assertTrue(did, msg)

            data = json.loads((compare_dir / "compare.json").read_text(encoding="utf-8"))
            strategies = [row["strategy"] for row in data["rows"]]
            self.assertGreaterEqual(len(strategies), 2)
            for row in data["rows"]:
                # 复制到本机后路径必须指向本机对比目录
                self.assertEqual(row["run_dir"], f"runs/compare/{row['strategy']}")
                sub = compare_dir / row["strategy"]
                for name in ("result.json", "fcd.xml", "tls_states.xml", "queue.xml"):
                    self.assertTrue((sub / name).is_file(), f"{sub} 缺 {name}")

    def test_compare_bootstrap_keeps_existing(self):
        import bootstrap_demo as bd

        demo = ROOT / "demo" / "compare"
        if not (demo / "compare.json").is_file():
            self.skipTest("仓库里没有对比演示数据")

        with tempfile.TemporaryDirectory() as tmp:
            compare_dir = Path(tmp) / "compare"
            compare_dir.mkdir()
            mine = compare_dir / "compare.json"
            mine.write_text('{"schema_version": 1, "rows": []}', encoding="utf-8")
            did, msg = bd.bootstrap_compare(compare_dir, demo)
            self.assertFalse(did)
            self.assertIn("已有结果", msg)
            self.assertEqual(mine.read_text(encoding="utf-8"), '{"schema_version": 1, "rows": []}')

    # --- 多轮实验汇总快照：新克隆 / 清空 runs/ 后，展示面板不能整块消失 ---
    SNAPSHOT_NAME = "series_single_tls_20261202_182609"

    def test_bootstraps_series_snapshot(self):
        """干净 runs/ 要能被展示端扫到，否则「多轮实验」面板整块不渲染。"""
        import bootstrap_demo as bd

        demo = ROOT / "demo" / "series"
        if not (demo / self.SNAPSHOT_NAME / "series.json").is_file():
            self.skipTest("仓库里没有多轮实验快照")

        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp)
            did, msg = bd.bootstrap_series(runs, demo)
            self.assertTrue(did, msg)
            self.assertIn("非现场运行产物", msg)

            dest = runs / self.SNAPSHOT_NAME
            self.assertTrue((dest / "series.json").is_file())
            self.assertTrue((dest / "series_chart.svg").is_file())
            data = json.loads((dest / "series.json").read_text(encoding="utf-8"))
            self.assertEqual(data["schema_version"], 1)
            self.assertEqual([r["vph"] for r in data["rows"]], [300.0, 600.0, 900.0])
            self.assertIn("渐变", data["conclusion"]["finding"])
            # 快照里的路径与目录名自洽，bootstrap 后不需要重写
            for row in data["rows"]:
                self.assertTrue(row["run_dir"].startswith(f"runs/{self.SNAPSHOT_NAME}/"),
                                row["run_dir"])

            # 这条才是真正要守的：展示端能扫描、能出表、能出结论
            from t5.series_view import conclusion_lines, series_candidates, series_table_rows
            cands = series_candidates(runs)
            self.assertEqual(len(cands), 1)
            self.assertEqual(len(series_table_rows(cands[0]["doc"])), 4)  # 表头 + 3 行
            self.assertTrue(conclusion_lines(cands[0]["doc"]))

    def test_series_bootstrap_keeps_real_runs(self):
        """只要有一次现场真跑，就整体跳过，绝不覆盖别人的结果。"""
        import bootstrap_demo as bd

        demo = ROOT / "demo" / "series"
        if not demo.is_dir():
            self.skipTest("仓库里没有多轮实验快照")
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp)
            mine = runs / "series_my_own_20261203_101500"
            mine.mkdir()
            marker = '{"schema_version": 1, "rows": [{"vph": 123}], "marker": "mine"}'
            (mine / "series.json").write_text(marker, encoding="utf-8")

            did, msg = bd.bootstrap_series(runs, demo)
            self.assertFalse(did)
            self.assertIn("已有", msg)
            self.assertIn("mine", (mine / "series.json").read_text(encoding="utf-8"))
            self.assertFalse((runs / self.SNAPSHOT_NAME).exists())

    def test_series_bootstrap_force_overwrites_snapshot_files(self):
        import bootstrap_demo as bd

        demo = ROOT / "demo" / "series"
        if not demo.is_dir():
            self.skipTest("仓库里没有多轮实验快照")
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp)
            dest = runs / self.SNAPSHOT_NAME
            dest.mkdir()
            (dest / "series.json").write_text('{"marker": "old"}', encoding="utf-8")

            did, msg = bd.bootstrap_series(runs, demo, force=True)
            self.assertTrue(did, msg)
            self.assertNotIn("marker", (dest / "series.json").read_text(encoding="utf-8"))
            self.assertTrue((dest / "series_chart.svg").is_file())

    def test_series_bootstrap_missing_snapshot_is_noop(self):
        """快照缺失/不完整时安静跳过，不能让启动脚本崩。"""
        import bootstrap_demo as bd

        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "runs"
            empty_demo = Path(tmp) / "no_such_demo"
            did, msg = bd.bootstrap_series(runs, empty_demo)
            self.assertFalse(did)
            self.assertIn("没有", msg)
            empty_demo.mkdir()
            did, msg = bd.bootstrap_series(runs, empty_demo)
            self.assertFalse(did)
            self.assertIn("不完整", msg)
            self.assertFalse(runs.exists())

    def test_main_wires_series_bootstrap(self):
        """main() 必须真的调用 bootstrap_series，否则 start_all.bat 引导不到。"""
        import bootstrap_demo as bd
        from unittest.mock import patch

        if not (ROOT / "demo" / "series" / self.SNAPSHOT_NAME / "series.json").is_file():
            self.skipTest("仓库里没有多轮实验快照")
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp)
            with patch.object(bd, "bootstrap", return_value=(False, "skip")), \
                    patch.object(bd, "bootstrap_compare", return_value=(False, "skip")), \
                    patch.object(bd, "bootstrap_agent_trace", return_value=(False, "skip")):
                rc = bd.main(["--series-dir", str(runs), "--quiet"])
            self.assertEqual(rc, 0)
            self.assertTrue((runs / self.SNAPSHOT_NAME / "series.json").is_file())


class TestAgentRobustness(unittest.TestCase):
    def test_duration_from_text_handles_colloquial_minutes(self):
        from agent.agent_mcp import duration_from_text

        self.assertEqual(duration_from_text("仿真600秒"), 600)
        self.assertEqual(duration_from_text("跑10分钟"), 600)
        self.assertEqual(duration_from_text("仿真5分钟"), 300)
        self.assertEqual(duration_from_text("simulate 2 min"), 120)
        self.assertIsNone(duration_from_text("路口跑一下"))

    def test_offline_benchmark_cases_all_pass(self):
        import agent_benchmark as ab

        cases = json.loads(
            (ROOT / "demo" / "agent_benchmark_cases.json").read_text(encoding="utf-8")
        )["cases"]
        results = [ab.offline_case(case) for case in cases]
        failed = [r["id"] for r in results if not r["passed"]]
        self.assertEqual(failed, [], f"离线兜底没认出：{failed}")


class TestExperimentSeries(unittest.TestCase):
    """多轮实验内核：解析 / 规格 / 结论 / 汇总契约（不真跑 SUMO）。"""

    # ---------- 原话解析 ----------
    def test_parse_sweep_values_extracts_explicit_list(self):
        from agent.experiment_series import parse_sweep_values

        self.assertEqual(parse_sweep_values("试 300/600/900 三个流量，看等待哪里突增"),
                         [300.0, 600.0, 900.0])
        self.assertEqual(parse_sweep_values("流量 200 400 800 veh/h"), [200.0, 400.0, 800.0])
        self.assertEqual(parse_sweep_values("每轮600秒，流量900"), [900.0])
        # 裸数字不带流量语境不能误吃：600 是秒不是 vph
        self.assertIsNone(parse_sweep_values("跑600秒"))
        self.assertIsNone(parse_sweep_values(""))

    def test_parse_sweep_values_filters_out_of_range(self):
        from agent.experiment_series import parse_sweep_values

        self.assertEqual(parse_sweep_values("流量 10 300 600 99999"), [300.0, 600.0])

    def test_parse_strategy_and_duration(self):
        from agent.experiment_series import parse_duration, parse_strategy

        self.assertEqual(parse_strategy("用感应控制扫一遍"), "actuated")
        self.assertEqual(parse_strategy("固定配时下的流量扫描"), "static")
        self.assertIsNone(parse_strategy("随便跑跑"))
        self.assertEqual(parse_duration("每轮跑10分钟"), 600.0)
        self.assertEqual(parse_duration("600秒"), 600.0)
        self.assertIsNone(parse_duration("没有时长的句子"))

    # ---------- 规格归一 ----------
    def test_normalize_spec_params_win_over_text(self):
        from agent.experiment_series import normalize_spec

        spec = normalize_spec(
            {"scene_id": "single_tls", "vph_list": [500, 1000], "strategy": "static", "seed": 7},
            "试 300 600 900 流量，用感应控制，每轮10分钟",
        )
        self.assertEqual(spec["values"], [500.0, 1000.0])
        self.assertEqual(spec["strategy"], "static")
        self.assertEqual(spec["seed"], 7)
        self.assertEqual(spec["sweep_var"], "vph")

    def test_normalize_spec_falls_back_to_text_then_default(self):
        from agent.experiment_series import DEFAULT_SWEEP, normalize_spec

        spec = normalize_spec({"scene_id": "single_tls"}, "试 250 500 流量")
        self.assertEqual(spec["values"], [250.0, 500.0])
        spec2 = normalize_spec({"scene_id": "single_tls"}, "")
        self.assertEqual(spec2["values"], list(DEFAULT_SWEEP))
        self.assertEqual(spec2["duration_s"], 600.0)
        self.assertEqual(spec2["seed"], 42)

    def test_normalize_spec_rejects_unknown_scene_and_single_point(self):
        from agent.experiment_series import normalize_spec

        with self.assertRaises(RuntimeError):
            normalize_spec({"scene_id": "no_such_scene"}, "")
        with self.assertRaises(RuntimeError):
            normalize_spec({"scene_id": "single_tls", "vph_list": [600]}, "")

    # ---------- 结论生成 ----------
    @staticmethod
    def _rows(waiting, speeds, vphs=(300, 600, 900)):
        return [
            {
                "vph": float(v), "strategy": "actuated",
                "mean_speed_ms": s, "avg_waiting_time_s": w,
                "avg_travel_time_s": 30.0, "avg_time_loss_s": 4.0,
                "vehicles_completed": 90, "completion_rate": 0.95,
                "avg_queue_veh": 0.2, "max_queue_veh": 1.6,
                "result_json": "runs/x/result.json", "run_dir": "runs/x",
            }
            for v, w, s in zip(vphs, waiting, speeds)
        ]

    def test_conclusion_detects_jump_point(self):
        from agent.experiment_series import build_conclusion

        spec = {"scene_id": "single_tls", "strategy": "actuated", "duration_s": 600.0, "seed": 42}
        c = build_conclusion(spec, self._rows([1.0, 2.0, 15.0], [11.0, 10.0, 7.0]))
        self.assertEqual(c["jump_vph"], 900.0)
        self.assertEqual(c["jump_delta_s"], 13.0)
        self.assertEqual(c["speed_trend"], "下降")
        self.assertIn("900", c["finding"])
        self.assertIn("固定种子 42", c["boundary"])

    def test_conclusion_flat_and_nonmonotonic_speed(self):
        from agent.experiment_series import build_conclusion

        spec = {"scene_id": "single_tls", "strategy": None, "duration_s": 600.0, "seed": 42}
        c = build_conclusion(spec, self._rows([0.1, 0.15, 0.2], [11.0, 11.5, 11.2]))
        self.assertIsNone(c["jump_vph"])
        self.assertIn("未逼近饱和", c["finding"])
        self.assertEqual(c["speed_trend"], "非单调")
        self.assertIn("非单调", c["finding"])

    def test_conclusion_does_not_overclaim_gradual_rise_as_jump(self):
        # 真跑数据：等待 8.74→10.34→10.75，增量 1.60→0.41 递减、相对增幅仅 18%，
        # 是渐变不是突增。以前「最大增量点=突增点」会误报「进入拥堵区」。
        from agent.experiment_series import build_conclusion

        spec = {"scene_id": "single_tls", "strategy": None, "duration_s": 600.0, "seed": 42}
        c = build_conclusion(spec, self._rows([8.74, 10.34, 10.75], [9.23, 8.88, 8.77]))
        self.assertIsNone(c["jump_vph"])
        self.assertIn("渐变", c["finding"])
        self.assertNotIn("加速跳变", c["finding"])
        self.assertIn("增量递减", c["finding"])

    # ---------- 汇总契约（monkeypatch run_one，不真跑 SUMO） ----------
    def test_run_series_writes_contract_and_dirs(self):
        import agent.experiment_series as es

        calls = []

        def fake_run_one(scene_id, vph, duration, seed, strategy, out_dir, gui, timeout):
            calls.append(vph)
            out_dir = Path(out_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            return {
                "metrics": {
                    "mean_speed_ms": {"value": 10.0},
                    "avg_waiting_time_s": 1.5,
                    "max_waiting_time_s": 5.0,
                    "avg_travel_time_s": 30.0,
                    "avg_time_loss_s": 4.0,
                    "vehicles_completed": 90,
                    "completion_rate": 0.95,
                    "avg_queue_veh": 0.2,
                    "max_queue_veh": 1.6,
                },
                "meta": {"params": {"strategy": strategy}, "scene_id": scene_id},
                "_out_dir": str(out_dir),
            }

        real_run_one = es.run_one
        es.run_one = fake_run_one
        try:
            with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
                spec = es.normalize_spec(
                    {"scene_id": "single_tls", "vph_list": [300, 600]}, ""
                )
                doc = es.run_series(spec, Path(tmp) / "series")
                path = Path(tmp) / "series" / "series.json"
                self.assertTrue(path.is_file())
                data = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(data["schema_version"], 1)
                self.assertEqual(len(data["rows"]), 2)
                self.assertEqual(calls, [300.0, 600.0])
                for row, vph in zip(data["rows"], (300.0, 600.0)):
                    self.assertEqual(row["vph"], vph)
                    self.assertIn("result_json", row)
                    self.assertIn("run_dir", row)
                self.assertIn("finding", data["conclusion"])
                self.assertIn("boundary", data["conclusion"])
                self.assertEqual(data["series_json"], doc["series_json"])
                chart = Path(tmp) / "series" / "series_chart.svg"
                self.assertTrue(chart.is_file(), "应生成答辩曲线 SVG")
                svg = chart.read_text(encoding="utf-8")
                self.assertIn("<svg", svg)
                self.assertIn("300", svg)
                self.assertIn("600", svg)
                self.assertIn("结论", svg)
        finally:
            es.run_one = real_run_one

    def test_render_series_svg_handles_null_queue(self):
        from agent.experiment_series import render_series_svg

        rows = self._rows([8.74, 10.34, 10.75], [9.23, 8.88, 8.77])
        rows[1]["avg_queue_veh"] = None  # 老产物缺排队字段，不能编 0 也不能崩
        doc = {
            "params": {"scene_id": "single_tls", "strategy": None,
                        "duration_s": 600.0, "seed": 42},
            "rows": rows,
            "conclusion": {"finding": "渐变，未见明确拐点", "boundary": "仅本条件成立"},
        }
        svg = render_series_svg(doc)
        self.assertIn("<svg", svg)
        self.assertIn("</svg>", svg)
        self.assertIn("—", svg)
        self.assertIn("seed42", svg)

    def test_planner_schema_contains_plan_series(self):
        from agent.llm_planner import ALLOWED_ACTIONS

        schema = ALLOWED_ACTIONS["PLAN_SERIES"]
        self.assertEqual(set(schema["required"]), {"scene_id", "vph_list"})
        self.assertIn("strategy", schema["properties"])

    def test_step_dispatches_plan_series_and_records_trace(self):
        """对话链路真的能接多轮任务：step() 分发 + obs 带结论 + 轨迹记到该动作。"""
        import asyncio
        from unittest.mock import patch

        from agent.agent_mcp import ChatSUMOAgentMCP
        from agent.state import AgentState
        from agent.trace import build_trace

        plan = {
            "action": "PLAN_SERIES",
            "params": {"scene_id": "single_tls", "vph_list": [300, 600]},
            "reason": "sweep requested",
            "decision": {"summary": "sweep"},
            "planner": "llm",
            "planner_model": "deepseek-chat",
        }
        fake_doc = {
            "series_json": "runs/series_test/series.json",
            "rows": [
                {"vph": 300.0, "mean_speed_ms": 9.0, "avg_waiting_time_s": 8.0,
                 "avg_travel_time_s": 40.0, "vehicles_completed": 46},
                {"vph": 600.0, "mean_speed_ms": 8.8, "avg_waiting_time_s": 10.0,
                 "avg_travel_time_s": 44.0, "vehicles_completed": 92},
            ],
            "conclusion": {"finding": "渐变", "boundary": "仅本条件成立"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            state = AgentState.create("试 300/600 两个流量", tmp)
            agent = ChatSUMOAgentMCP(None, llm=None)
            with patch("agent.agent_mcp.decide_next_action", return_value=plan), patch(
                "agent.experiment_series.run_series", return_value=fake_doc
            ) as run_mock:
                asyncio.run(agent.step(state))
            rec = state.history[-1]
            self.assertEqual(rec.action, "PLAN_SERIES")
            self.assertEqual(rec.observation["status"], "ok")
            self.assertEqual(rec.observation["finding"], "渐变")
            self.assertEqual(len(rec.observation["rows_summary"]), 2)
            self.assertEqual(state.context["planner"], "llm")
            self.assertEqual(run_mock.call_args[0][0]["values"], [300.0, 600.0])
            trace = build_trace(state, "试 300/600 两个流量")
            self.assertIn("PLAN_SERIES", [s["action"] for s in trace["steps"]])
            self.assertEqual(trace["steps"][0]["planner"], "llm")

    def test_planner_rejects_invented_scene_for_plan_series(self):
        """PLAN_SERIES 与 LOAD_SCENE 一样：模型编的 scene_id 必须被代码拦下。"""
        import asyncio
        import os
        from unittest.mock import patch

        from agent.llm_planner import decide_next_action
        from agent.state import AgentState

        raw = json.dumps({
            "action": "PLAN_SERIES",
            "params": {"scene_id": "invented_scene", "vph_list": [300, 600]},
            "reason": "sweep",
            "decision": {"summary": "sweep"},
        })

        async def fake_chat(messages, config=None):
            return raw

        with tempfile.TemporaryDirectory() as tmp:
            state = AgentState.create("试 300/600 两个流量", tmp)
            with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}), patch(
                "agent.llm_planner._openai_chat", new=fake_chat
            ):
                plan = asyncio.run(decide_next_action(None, state))
            self.assertEqual(plan["planner"], "rule")
            self.assertIn("not in scene index", plan["planner_error"])

    def test_chat_planner_config_has_gateway_fallback(self):
        """local_env.bat 只带 KEY 时，对话链路仍必须显式带上 base_url/model。"""
        import os
        from unittest.mock import patch

        import app_chat

        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}, clear=False):
            cfg = app_chat._planner_llm()
        self.assertIsNotNone(cfg)
        self.assertIn("deepseek", cfg["base_url"])
        self.assertEqual(cfg["model"], "deepseek-chat")


class TestAgentTraceBootstrap(unittest.TestCase):
    def test_bootstrap_agent_trace_keeps_real_trace(self):
        import bootstrap_demo as bd

        demo = ROOT / "demo" / "agent_trace.json"
        if not demo.is_file():
            self.skipTest("仓库里没有 Agent 轨迹样例")
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "session_chat"
            run_dir.mkdir()
            did, _ = bd.bootstrap_agent_trace(run_dir, demo)
            self.assertTrue(did)
            dest = run_dir / "agent_trace.json"
            self.assertTrue(dest.is_file())

            dest.write_text('{"marker": "my_real_trace"}', encoding="utf-8")
            did, msg = bd.bootstrap_agent_trace(run_dir, demo)
            self.assertFalse(did)
            self.assertIn("已有", msg)
            self.assertIn("my_real_trace", dest.read_text(encoding="utf-8"))


class TestLauncherContract(unittest.TestCase):
    def test_start_all_brings_up_second_replay_server(self):
        bat = ROOT / "start_all.bat"
        raw = bat.read_bytes()
        self.assertEqual(sum(byte > 127 for byte in raw), 0,
                         "start_all.bat 必须保持纯 ASCII（cmd 会劈开多字节字符）")
        text = raw.decode("ascii")
        self.assertIn(":port_busy 8766", text)
        self.assertIn("t3_replay_server.py --port 8766", text)
        self.assertIn(r"--run-dir runs\compare\static", text)


class TestAgentTrace(unittest.TestCase):
    def _step(self, idx, action, params, thought, observation=None, kpi=None):
        return SimpleNamespace(
            idx=idx, action=action, params=params, thought=thought,
            observation=observation, kpi=kpi,
        )

    def test_trace_records_planner_and_tool_chain(self):
        from agent import trace as at

        state = SimpleNamespace(
            context={
                "planner": "rule",
                "planner_error": "Missing OPENAI_API_KEY",
                "loaded_scene": "single_tls",
                "strategy": "actuated",
                "duration_s": 600,
                "demand": {"vph": 300, "source": "用户原话"},
            },
            history=[
                self._step(1, "LOAD_SCENE", {"scene_id": "single_tls"}, "认出单路口"),
                self._step(2, "BUILD_ROUTES", {"vph": 300}, "按原话重建车流"),
            ],
        )
        events = [
            {"type": "action_end", "t_rel": 1.2, "planner": "llm",
             "planner_model": "deepseek-chat", "planner_error": None},
            {"type": "action_end", "t_rel": 5.6, "planner": "rule",
             "planner_model": None, "planner_error": "Missing OPENAI_API_KEY"},
        ]
        trace = at.build_trace(
            state, "单路口场景，300 辆/小时，跑 600 秒", events,
            elapsed_s=9.5, result_json="runs/session_chat/result.json",
        )
        self.assertEqual(trace["schema_version"], 1)
        self.assertEqual(trace["planner"]["mode"], "rule")
        self.assertEqual(trace["scene"]["match_source"], "规则锚定兜底（L3）")
        self.assertEqual(trace["demand"]["vph"], 300)
        self.assertEqual(trace["tool_call_count"], 2)
        # 每步的决策者来自那一步的事件，不能被最后一步的回退覆盖
        self.assertEqual(trace["steps"][0]["planner"], "llm")
        self.assertEqual(trace["steps"][0]["planner_model"], "deepseek-chat")
        self.assertEqual(trace["steps"][1]["planner"], "rule")
        self.assertEqual(trace["steps"][0]["elapsed_s"], 1.2)
        self.assertEqual(trace["result_json"], "runs/session_chat/result.json")

    def test_headless_idx_zero_gets_sequence_numbers(self):
        from agent import trace as at

        state = SimpleNamespace(
            context={"planner": "llm", "planner_model": "deepseek-chat"},
            history=[self._step(0, "LOAD_SCENE", {}, ""), self._step(0, "RUN", {}, "")],
        )
        trace = at.build_trace(state, "跑一下", [])
        self.assertEqual([s["idx"] for s in trace["steps"]], [1, 2])

    def test_write_read_roundtrip_and_missing(self):
        from agent import trace as at

        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(at.read_trace(tmp))
            path = at.write_trace(tmp, {"schema_version": 1, "steps": []})
            self.assertEqual(path.name, "agent_trace.json")
            self.assertEqual(at.read_trace(tmp)["schema_version"], 1)


class TestPlaybackSpeed(unittest.TestCase):
    """回放调速：默认慢速、可动态改倍速、并排两路共用同一倍速。"""

    def test_default_interval_is_two_times_speed(self):
        import t3_replay_server as rp
        from unittest.mock import patch

        with patch.object(sys, "argv", ["t3_replay_server.py"]):
            args = rp.parse_args()
        self.assertAlmostEqual(args.frame_interval, 0.5)
        self.assertAlmostEqual(1.0 / args.frame_interval, 2.0)

    def test_speed_flag_overrides_frame_interval(self):
        import t3_replay_server as rp
        from unittest.mock import patch

        with patch.object(sys, "argv", ["t3_replay_server.py", "--speed", "4"]):
            args = rp.parse_args()
        self.assertAlmostEqual(args.frame_interval, 0.25)

    def test_speed_action_changes_both_mounts(self):
        import argparse

        import t3_replay_server as rp

        args = argparse.Namespace(run_dir="", frame_interval=0.5, loop=True)
        left = rp.ReplayWorker(args, locked=True)
        right = rp.ReplayWorker(args, locked=True)

        class Handler:
            mount_prefix = "/left"

            def __init__(self):
                self.payload = None
                self.status = None

            def _json(self, payload, status=200):
                self.payload = payload
                self.status = status

        handler = Handler()
        rp.dispatch_api(
            handler, left, "/api/control",
            {"action": ["speed"], "value": ["4"]},
            {"/left": left, "/right": right},
        )
        self.assertEqual(handler.status, 200)
        self.assertTrue(handler.payload["ok"])
        self.assertAlmostEqual(handler.payload["speed"], 4.0)
        # 两路共用同一个 args Namespace，改一处即同步变速
        self.assertAlmostEqual(right.args.frame_interval, 0.25)

    def test_speed_action_rejects_invalid_value(self):
        import argparse

        import t3_replay_server as rp

        args = argparse.Namespace(run_dir="", frame_interval=0.5, loop=True)
        worker = rp.ReplayWorker(args, locked=True)

        class Handler:
            mount_prefix = ""

            def __init__(self):
                self.payload = None
                self.status = None

            def _json(self, payload, status=200):
                self.payload = payload
                self.status = status

        handler = Handler()
        rp.dispatch_api(
            handler, worker, "/api/control",
            {"action": ["speed"], "value": ["oops"]}, {},
        )
        self.assertEqual(handler.status, 400)
        self.assertFalse(handler.payload["ok"])
        self.assertAlmostEqual(args.frame_interval, 0.5)

    def test_scene_geometry_exposes_inner_junctions(self):
        import t3_replay_server as rp

        net = ROOT / "demo" / "compare" / "actuated" / "net.net.xml"
        scene = rp.load_scene_geometry(net)
        self.assertTrue(scene["junctions"])
        self.assertTrue(any(j["id"] == "A0" for j in scene["junctions"]))

    def test_demo_page_has_map_view_and_speed_controls(self):
        import serve_demo as sd

        html = sd.render_index(
            [("/left", ROOT / "actuated"), ("/right", ROOT / "static")], ""
        )
        self.assertIn("view=map", html)
        self.assertIn("action=speed", html)
        self.assertIn('"/left/api/control"', html)
        self.assertNotIn("__LEFT__", html)
        self.assertNotIn("__APIS__", html)
        self.assertNotIn("start_all.bat", html)


class TestFullReplayBundle(unittest.TestCase):
    """一次性回放包：离线预设与服务端导出结构必须一致。"""

    PRESETS = ROOT / "frontend" / "t3-map" / "public" / "presets"

    def test_presets_cover_all_three_cases(self):
        for case in ("actuated", "static", "session"):
            path = self.PRESETS / f"{case}.json"
            self.assertTrue(path.is_file(), f"缺少预设 {path}")
            doc = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(doc["case_id"], case)
            self.assertGreater(doc["frame_count"], 0)
            self.assertEqual(len(doc["frames"]), doc["frame_count"])
            self.assertIn("lanes", doc["scene"])
            frame = doc["frames"][0]
            self.assertIn("vehicles", frame)
            self.assertIn("traffic_lights", frame)
            self.assertIn("time_s", frame)

    def test_bundle_from_dir_matches_preset_shape(self):
        import t3_replay_server as rp

        bundle = rp.build_replay_bundle_from_dir(
            ROOT / "demo" / "compare" / "actuated", "actuated"
        )
        self.assertEqual(bundle["case_id"], "actuated")
        self.assertEqual(bundle["frame_count"], 600)
        self.assertEqual(bundle["frames"][0]["time_s"], 0.0)
        self.assertEqual(bundle["frames"][-1]["time_s"], 599.0)
        self.assertIsInstance(bundle["frames"][0]["traffic_lights"], list)

    def test_replay_case_sources_accepts_slot_and_dir_names(self):
        import argparse

        import serve_demo as sd
        import t3_replay_server as rp

        args = argparse.Namespace(
            run_dir=str(ROOT / "demo" / "compare" / "actuated"),
            frame_interval=0.5,
            loop=True,
        )
        worker = rp.ReplayWorker(args, locked=True)
        sources = sd.replay_case_sources({"/left": worker, "/right": worker})
        self.assertIs(sources["left"], worker)
        self.assertIs(sources["actuated"], worker)


if __name__ == "__main__":
    unittest.main(verbosity=2)
