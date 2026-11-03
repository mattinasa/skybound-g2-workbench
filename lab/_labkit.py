# -*- coding: utf-8 -*-
"""实验脚本共用的小工具（不参与任何业务逻辑，只负责"让 import 能成功"）。

两个坑，先替你填掉：
1. provider 脚本里写的是 `from NetGenerate.net_generate import NetGenerate`，
   属于"以 providers/ 为根"的导入，所以必须把 providers/ 加进 sys.path。
2. 被 @mcp.tool() 装饰过的函数，拿到的不是普通函数而是 FastMCP 的 FunctionTool 对象，
   直接调用会报 'FunctionTool' object is not callable，要取它内部的 .fn。
   （注意各 provider 用的 fastmcp 来源不同，行为不一致：有的返回 FunctionTool，有的还是函数本身，
     所以下面统一用 raw() 兼容两种。）
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROVIDERS = os.path.join(ROOT, "providers")


def setup_path() -> str:
    """把项目根目录和 providers/ 都加进 import 搜索路径。"""
    for p in (PROVIDERS, ROOT):
        if p not in sys.path:
            sys.path.insert(0, p)
    return ROOT


def raw(tool):
    """取回被 @mcp.tool() 包装前的原始函数。"""
    return getattr(tool, "fn", tool)
