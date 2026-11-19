"""无模型时的确定性场景锚定——兜底路径，不是主路径。

分工
----
- 主路径：对话里能调模型时，由模型读 ``scenes/index.json`` 的 name/description
  自己判断该用哪个场景（提示词见 ``agent/llm_planner.py``）；代码只校验它给的
  ``scene_id`` 是否真实存在，不替它做语义判断。
- 兜底：模型不可用（没有 Key、网络不通、输出不是合法 JSON）时，才用这里的
  确定性规则把「用户说的是场景库里已有的场景」认出来，避免规则回退一律
  现场建网、最后跑出一张和用户预期无关的网格。

为什么匹配词不写死
------------------
语言习惯无穷，手写别名永远补不全；更糟的是写错归属——「十字路口」到底指
``cross_test`` 还是 ``single_tls``，靠人拍脑袋写进代码就会静默跑错场景。
所以匹配词全部从场景索引派生：

    "单路口信号控制场景（4进口）" -> 单路口信号控制场景 / 单路口信号控制 / 单路口
    "3x3 预设网格路口"            -> 3x3 预设网格路口 / 3x3
    "十字路口场景（四方向直行）"  -> 十字路口场景 / 十字路口
    "双路口信号走廊（T4 泛化自测）" -> 双路口信号走廊 / 双路口

一组以后新增场景，只要把 name 写清楚（「单路口信号控制」而不是「场景 B」），
这里不用改一行代码。纯尺寸别名（2x2、3x3）太宽泛，要求句中带「场景/预设」之类
才算数——「生成一个 2x2 网格的路网」是建网请求，不是要用预设场景。
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from typing import Iterable

SCENES_INDEX = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scenes", "index.json"
)

# 从场景名尾部剥掉的修饰词，长的先剥；剥到不再变化为止。
_SUFFIXES = (
    "预设网格路口",
    "信号控制",
    "信号走廊",
    "网格路口",
    "场景",
    "测试",
    "网格",
    "走廊",
)

_BRACKETS = re.compile(r"[（(][^）)]*[）)]")
# 以尺寸开头的说法都算弱别名：2x2、3x3、「2x2 网格」——
# 「生成一个 2x2 网格的路网」是建网请求，不能当成要用预设场景。
_SIZE_ONLY = re.compile(r"^\d+x\d+")

# 弱别名（纯尺寸）需要这些词之一才算"要用某个场景"
SCENE_HINTS = ("场景", "预设", "跑一下", "用那个", "那个", "这个")

_cache: tuple[float, dict[str, list[str]]] | None = None


def _normalize(text: str) -> str:
    """全角转半角、×→x、去空白、小写，让「2×2」与「2x2」等价。"""
    folded = unicodedata.normalize("NFKC", text or "").replace("×", "x")
    return "".join(folded.split()).lower()


def _strip_suffixes(name: str) -> list[str]:
    """"单路口信号控制场景" -> [全名, 单路口信号控制, 单路口]。"""
    chain = [name]
    current = name
    changed = True
    while changed:
        changed = False
        for suffix in sorted(_SUFFIXES, key=len, reverse=True):
            if current.endswith(suffix) and len(current) > len(suffix):
                current = current[: -len(suffix)].strip()
                chain.append(current)
                changed = True
                break
    return chain


def _load_aliases() -> dict[str, list[str]]:
    """scene_id -> 派生出来的说法。索引文件变了才重读。"""
    global _cache
    try:
        mtime = os.path.getmtime(SCENES_INDEX)
    except OSError:
        return {}
    if _cache is not None and _cache[0] == mtime:
        return _cache[1]

    try:
        with open(SCENES_INDEX, encoding="utf-8") as stream:
            index = json.load(stream)
    except Exception:
        return {}

    entries = index if isinstance(index, list) else index.get("scenes", [])
    aliases: dict[str, list[str]] = {}
    for entry in entries:
        scene_id = str(entry.get("id") or "").strip()
        if not scene_id:
            continue
        words = {scene_id}
        name = _BRACKETS.sub("", str(entry.get("name") or "")).strip()
        if name:
            words.update(_strip_suffixes(name))
        kept = [word for word in words if len(_normalize(word)) >= 2]
        if kept:
            aliases[scene_id] = kept

    _cache = (mtime, aliases)
    return aliases


def match_scene(text: str) -> tuple[str, str] | None:
    """从一句话里判断用户指的是哪个预设场景。

    返回 ``(scene_id, 命中的词)``，没命中返回 ``None``。命中多个时取最长别名。
    """
    normalized = _normalize(text)
    if not normalized:
        return None

    has_scene_hint = any(hint in normalized for hint in SCENE_HINTS)
    best: tuple[str, str] | None = None

    for scene_id, words in _load_aliases().items():
        for word in words:
            key = _normalize(word)
            if not key or key not in normalized:
                continue
            if _SIZE_ONLY.match(key) and not has_scene_hint:
                continue
            if best is None or len(key) > len(_normalize(best[1])):
                best = (scene_id, word)

    return best


def known_scene_ids() -> Iterable[str]:
    return list(_load_aliases())
