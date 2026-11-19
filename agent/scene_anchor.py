"""把"用户说的是哪个场景"从大模型手里拿回来。

为什么要有这个模块
------------------
对话里说「单路口场景，车流 300 辆/小时，仿真 600 秒」，模型有时候会选
BUILD_NET——现场用 netgenerate 生成一个 3x3 网格。画面于是成了一个
2x2 的方格网，指标也是在那张网上算的。用户以为在看单路口，实际上跑的是
另一张路网，而且他不会收到任何提示。

场景库是确定的、只有几个，名字都写在 scenes/index.json 里，没必要让模型猜。
这里用一张小别名表做确定性匹配：命中就把 BUILD_NET 改写成 LOAD_SCENE；
匹配不到不干预，仍然按模型的意思建网（比如用户真的要一张新路网）。

别名分强弱两档：
- 强别名（单路口、双路口、场景 id）本身就足够明确，命中即用；
- 弱别名（网格、2x2、3x3、信号）太宽泛——「生成一个 2x2 网格」是建网请求，
  不是要用 preset_grid3x3，所以要求句子里同时出现「场景」或「预设」。
"""

from __future__ import annotations

import unicodedata
from typing import Iterable

# 场景 id -> 用户可能说出的别名
STRONG_ALIASES: dict[str, list[str]] = {
    "single_tls": ["单路口", "单个路口", "单信号", "十字路口", "single_tls"],
    "twin_junction": ["双路口", "两个路口", "twin_junction"],
    "cross_test": ["十字测试", "cross_test"],
    "single_test": ["single_test"],
    "preset_grid3x3": ["preset_grid3x3"],
}

WEAK_ALIASES: dict[str, list[str]] = {
    "single_test": ["2x2", "网格测试"],
    "preset_grid3x3": ["3x3", "九宫格", "网格"],
    "twin_junction": ["twin"],
    "cross_test": ["cross"],
}

# 弱别名需要句中带这些词才算"要用某个场景"
SCENE_HINTS = ("场景", "预设", "跑一下", "用那个")


def _normalize(text: str) -> str:
    """全角转半角、×→x、去空白、小写，让「2×2」与「2x2」等价。"""
    folded = unicodedata.normalize("NFKC", text or "").replace("×", "x")
    return "".join(folded.split()).lower()


def match_scene(text: str) -> tuple[str, str] | None:
    """从一句话里判断用户指的是哪个预设场景。

    返回 ``(scene_id, 命中的词)``，没命中返回 ``None``。
    命中多个时取最长别名——「2x2 网格」应该算 single_test 而不是"网格"。
    """
    normalized = _normalize(text)
    if not normalized:
        return None

    has_scene_hint = any(hint in normalized for hint in SCENE_HINTS)
    best: tuple[str, str] | None = None

    def consider(scene_id: str, alias: str) -> None:
        nonlocal best
        key = _normalize(alias)
        if not key or key not in normalized:
            return
        if best is None or len(key) > len(_normalize(best[1])):
            best = (scene_id, alias)

    for scene_id, aliases in STRONG_ALIASES.items():
        for alias in aliases:
            consider(scene_id, alias)

    if has_scene_hint:
        for scene_id, aliases in WEAK_ALIASES.items():
            for alias in aliases:
                consider(scene_id, alias)

    return best


def known_scene_ids() -> Iterable[str]:
    return list(STRONG_ALIASES)
