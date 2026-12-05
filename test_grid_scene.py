"""动态网格路网（任务A）回归测试：纯规则，不依赖 LLM / 长仿真。

跑法（项目根目录）：
    .venv\\Scripts\\python.exe -m unittest test_grid_scene -v
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import grid_scene as gs  # noqa: E402
import chat_sim  # noqa: E402
from t5.run_case import find_sumo_tools  # noqa: E402


def _tools() -> dict:
    sumo, duarouter, home = find_sumo_tools()
    ng = Path(home) / "bin" / "netgenerate.exe"
    if not ng.is_file():
        ng = Path(shutil.which("netgenerate") or "")
    return {"sumo": sumo, "duarouter": duarouter, "netgenerate": ng}


class ValidateParamsTests(unittest.TestCase):
    def test_grid_template_no_fallback(self):
        p = chat_sim.validate_params({
            "template": "grid_2x2", "flow_north": 1600, "flow_south": 600,
            "flow_east": 1400, "flow_west": 400, "cycle_s": 60,
            "event_type": "workzone", "event_position": "北第一个进口",
        })
        self.assertEqual(p["template"], "grid_2x2")
        self.assertEqual(p["grid_n"], 2)
        self.assertIsNone(p["_template_fallback"])
        self.assertEqual(p["direction_flows"],
                         {"北": 1600.0, "南": 600.0, "东": 1400.0, "西": 400.0})
        self.assertEqual(p["cycle_s"], 60)
        self.assertEqual(p["event_position"], "北第一个进口")

    def test_cross_template_falls_back_flows(self):
        p = chat_sim.validate_params({
            "template": "cross_1x1", "ns_vph": 800, "ew_vph": 400,
        })
        self.assertEqual(p["grid_n"], 1)
        self.assertEqual(p["direction_flows"],
                         {"北": 400.0, "南": 400.0, "东": 200.0, "西": 200.0})

    def test_direction_flow_clamped(self):
        p = chat_sim.validate_params({"template": "grid_2x2", "flow_north": 99999})
        self.assertLessEqual(p["direction_flows"]["北"], 8000)


class GridRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tools = _tools()
        cls.tmp = tempfile.mkdtemp(prefix="gs_unittest_")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _runtime(self, n, tag):
        params = {
            "template": f"grid_{n}x{n}", "grid_n": n,
            "grid_length_m": 200, "cycle_s": 60, "green_split": 0.5,
            "direction_flows": {"北": 1600, "南": 600, "东": 1400, "西": 400},
            "event_type": "workzone", "event_position": "北第一个进口",
            "event_start_s": 100, "event_end_s": 400,
        }
        return gs.resolve_runtime(params, Path(self.tmp) / tag,
                                  self.tools, [])

    def test_grid2x2_structure(self):
        rt = self._runtime(2, "g2")
        self.assertTrue(rt["dynamic"])
        self.assertEqual(rt["grid_n"], 2)
        self.assertEqual(len(rt["scene"]["tls_ids"]), 4)
        self.assertEqual(len(rt["scene"]["entry_edges"]), 8)

    def test_edge_flows_split(self):
        rt = self._runtime(2, "g2f")
        flows = rt["edge_flows"]
        north = [v for e, v in flows.items()
                 if e in {x["id"] for x in rt["scene"]["entry_edges"]
                          if x["side"] == "北"}]
        self.assertEqual(sum(north), 1600.0)

    def test_event_edge_resolution(self):
        rt = self._runtime(2, "g2e")
        cases = {
            "北第一个进口": ("北", 1), "北2": ("北", 2),
            "N1": ("北", 1), "南进口二": ("南", 2), "W2": ("西", 2),
        }
        for spec, (side, idx) in cases.items():
            e = gs.resolve_event_edge(rt, spec)
            self.assertIsNotNone(e, spec)
            self.assertEqual(e["side"], side, spec)
            cands = sorted(
                [x for x in rt["scene"]["entry_edges"] if x["side"] == side],
                key=gs._entry_order_key)
            self.assertEqual(e["id"], cands[idx - 1]["id"], spec)

    def test_tls_additional_both_strategies(self):
        rt = self._runtime(2, "g2t")
        params = {"cycle_s": 60, "green_split": 0.5}
        for strategy in ("actuated", "static"):
            p = gs.build_tls_additional(rt, strategy, params,
                                        Path(self.tmp) / "tls", [])
            txt = p.read_text(encoding="utf-8")
            self.assertEqual(txt.count("<tlLogic"), 4)
            self.assertIn(f'type="{strategy}"', txt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
