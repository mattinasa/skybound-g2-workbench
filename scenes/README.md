# 场景库（scenes/）

这里是"对话能调用预设场景"的唯一数据源。**一组维护，二组只读。**

## 目录约定

```
scenes/
  index.json                 ← 所有场景的清单（A 和 B 都从这里读）
  <scene_id>/
    scene.json               ← 该场景的详细描述（入口边、默认参数、合法范围）
    net.net.xml              ← 路网本体
    routes.rou.xml           ← 可选：自带默认路线
```

生成方式（不要手写，避免三处不一致）：

```bat
.venv\Scripts\python.exe tools\make_scene.py --net <你的net.xml> --id <场景id> --name "<中文名>"
```

## 三个字段是契约，改之前必须三方确认

| 字段 | 谁用 | 用途 |
|---|---|---|
| `id` | A | 用户说"那个预设路口"时，解析到这个 id |
| `default_params` | A | 判断"用户没说"时该不该追问（有默认值就明示使用，不再反问） |
| `entry_edges` | A / B | 用户说"入口流量 600"时，落到具体哪条边（`primary: true` 的 4 条是四侧主入口） |

## 当前场景

| id | 名称 | 说明 |
|---|---|---|
| `preset_grid3x3` | 3x3 预设网格路口 | 离线生成，24 条边 / 12 入口 / 12 出口，**边无街道名，只能按 edge id 引用** |

## 为什么强调"只能按 edge id"

`generate_flow_route` 原本用 `edge.get("name")` 匹配边，而本路网 100% 的边没有 `name` 属性，
照原样传入街道名会抛 `IndexError`。这是 B2 必须修的点，场景层用 id 就是绕开这个坑。
