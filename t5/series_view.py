"""多轮实验展示的纯逻辑：扫描 series 目录、拼曲线数据与逐点指标表。

与 t5/summary.py 同一套原则：纯函数、不碰 Streamlit、不调模型；
只写 series.json 里已有的数，缺字段一律 None（页面显示「—」），绝不编 0。
数据契约见 docs/接口约定_series.md（主人：夏/T5）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

#: 流量点合法范围（与夏的 agent/experiment_series.py 的 MIN_VPH/MAX_VPH 一致）
MIN_VPH, MAX_VPH = 50.0, 5000.0


def parse_vph_input(text: str) -> list[float] | None:
    """解析侧边栏「流量点」输入框的纯数字串：300 600 900 / 300,600,900 等。

    与 agent.experiment_series.parse_sweep_values 的区别：那个函数是给
    「自然语言原话」设计的，要求数字附近有「流量/vph」等关键词；这里是
    纯数字输入框，直接按分隔符切分转数字即可。升序去重、过滤超范围值，
    不足两个不同值返回 None（只扫一个点构不成趋势）。
    """
    if not text or not str(text).strip():
        return None
    import re
    parts = re.split(r"[\s,，、/]+", str(text).strip())
    values: list[float] = []
    for part in parts:
        if not part:
            continue
        try:
            values.append(float(part))
        except ValueError:
            continue
    valid = sorted({v for v in values if MIN_VPH <= v <= MAX_VPH})
    return valid if len(valid) >= 2 else None

#: 逐点指标表的列：(字段路径, 列名, 单位, 小数位)——与夏的样例表一致
_SERIES_COLUMNS: tuple[tuple[str, str, str, int], ...] = (
    ("vph", "流量", "veh/h", 0),
    ("mean_speed_ms", "均速", "m/s", 2),
    ("avg_waiting_time_s", "平均等待", "s", 2),
    ("avg_travel_time_s", "平均行程", "s", 2),
    ("vehicles_completed", "完成车辆", "辆", 0),
    ("avg_queue_veh", "平均排队", "辆", 2),
    ("max_queue_veh", "峰值排队", "辆", 2),
)

#: 曲线要画的两条线：等待（越高越堵）与排队（同）
_CHART_KEYS: tuple[tuple[str, str], ...] = (
    ("avg_waiting_time_s", "平均等待 (s)"),
    ("avg_queue_veh", "平均排队 (辆)"),
)


def _fmt(value: Any, digits: int) -> str:
    """数字格式化；None / 非数字一律「—」，绝不显示成 0。"""
    if value is None:
        return "—"
    try:
        return f"{float(value):,.{digits}f}"
    except (TypeError, ValueError):
        return "—"


def _strategy_label(strategy: Any) -> str:
    if strategy in (None, "", "default"):
        return "默认配时"
    return str(strategy)


def series_candidates(runs_dir: Path | None = None) -> list[dict[str, Any]]:
    """扫描 runs/series_*/series.json，按目录名（含时间戳）倒序。

    每个条目：{label, dir, doc}。坏 JSON / 缺 doc 的目录跳过，不抛错。
    """
    base = Path(runs_dir) if runs_dir else ROOT / "runs"
    if not base.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for d in sorted(base.glob("series_*"), reverse=True):
        path = d / "series.json"
        if not path.is_file():
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict) or not doc.get("rows"):
            continue
        params = doc.get("params") or {}
        values = params.get("values") or []
        stamp = d.name[len("series_"):]  # scene_id_YYYYMMDD_HHMMSS
        parts = stamp.rsplit("_", 2)
        hhmmss = (f"{parts[-1][:2]}:{parts[-1][2:4]}:{parts[-1][4:]}"
                  if len(parts) == 3 and len(parts[-1]) == 6 else stamp)
        label = (f"{params.get('scene_id', '?')} · {_strategy_label(params.get('strategy'))}"
                 f" · {'/'.join(str(int(v)) for v in values)} veh/h · {hhmmss}")
        out.append({"label": label, "dir": d, "doc": doc})
    return out


def chart_frame(doc: dict[str, Any]) -> dict[str, list[float | None]]:
    """折线图数据：横轴 vph，两条线（等待 / 排队）。缺数保持 None，不编 0。"""
    rows = [r for r in (doc.get("rows") or []) if isinstance(r, dict)]
    rows.sort(key=lambda r: r.get("vph") or 0)
    frame: dict[str, list[float | None]] = {"流量 (veh/h)": [r.get("vph") for r in rows]}
    for key, label in _CHART_KEYS:
        frame[label] = [r.get(key) for r in rows]
    return frame


def chart_dataframe(doc: dict[str, Any]):
    """把 chart_frame 的数据拼成 st.line_chart 可直接画的 DataFrame。

    关键：Series 必须带同一份流量索引。否则 pandas 按默认 0/1/2 对齐，
    与 300/600/900 的横轴对不上，整列变 NaN——表格有数但折线空白。
    """
    import pandas as pd

    frame = chart_frame(doc)
    idx = pd.Index([float(v) if v is not None else None for v in frame["流量 (veh/h)"]],
                   name="流量 (veh/h)")
    return pd.DataFrame(
        {label: pd.Series(frame[label], dtype="float64", index=idx)
         for _, label in _CHART_KEYS},
        index=idx,
    )


def series_table_rows(doc: dict[str, Any]) -> list[list[str]]:
    """逐点指标表：列名 + 每个流量点一行，缺项「—」。"""
    rows = [r for r in (doc.get("rows") or []) if isinstance(r, dict)]
    rows.sort(key=lambda r: r.get("vph") or 0)
    header = [label for _, label, _, _ in _SERIES_COLUMNS]
    body = [[_fmt(r.get(key), digits) + (f" {unit}" if unit and r.get(key) is not None else "")
             for key, _, unit, digits in _SERIES_COLUMNS] for r in rows]
    return [header] + body


def conclusion_lines(doc: dict[str, Any]) -> list[str]:
    """结论区文本：finding + 边界 + 口径，直接透传夏的规则产物，一字不改。"""
    c = doc.get("conclusion") or {}
    out: list[str] = []
    if c.get("finding"):
        out.append(f"**结论**：{c['finding']}")
    if c.get("boundary"):
        out.append(f"**适用边界**：{c['boundary']}")
    if c.get("metrics_note"):
        out.append(f"**指标口径**：{c['metrics_note']}")
    return out
