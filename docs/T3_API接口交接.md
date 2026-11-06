# T3 实时接口交接

服务地址：`http://127.0.0.1:8765`

## 1. `/api/state` 返回结构

固定为下面的包装结构，前端读取 `payload.state`：

```json
{
  "ok": true,
  "state": {
    "status": "running",
    "scene_id": "single_tls",
    "time_s": 104,
    "vehicle_count": 2,
    "vehicles": [
      {
        "id": "veh_0",
        "x": 128.42,
        "y": 200.0,
        "speed_ms": 10.3,
        "angle_deg": 90.0
      },
      {
        "id": "veh_1",
        "x": 200.0,
        "y": 86.75,
        "speed_ms": 7.8,
        "angle_deg": 0.0
      }
    ],
    "current_mean_speed_ms": 9.05,
    "traffic_lights": [
      {
        "id": "A0",
        "phase": 0,
        "state": "GGGggrrrrrGGGggrrrrr"
      }
    ],
    "error": null
  }
}
```

字段约定：

- `status`：`starting | switching | ready | running | paused | stopping | stopped | finished | error`
- `scene_id`：当前场景，当前支持 `single_tls` 和 `single_test`
- `time_s`：SUMO 仿真时间，单位秒
- `vehicle_count`：当前在途车辆总数
- `vehicles`：最多返回 200 辆车的可视化数据
- `speed_ms`：米/秒；前端自行显示为 km/h 时只做单位换算
- `current_mean_speed_ms`：当前在途车辆的瞬时均速，仅用于地图展示
- `traffic_lights[].state`：逐连接的红黄绿状态，字符分别为 `r/y/g/G`

完整文件见 `docs/api_state_sample.json`。

## 2. 指定场景

请求：

```text
GET /api/scene?scene=single_tls
GET /api/scene?scene=single_test
```

返回：

```json
{
  "ok": true,
  "scene_id": "single_tls",
  "scene": {
    "lane_count": 48,
    "traffic_light_ids": ["A0"],
    "bounds": {
      "min_x": 10.0,
      "min_y": 10.0,
      "max_x": 390.0,
      "max_y": 390.0
    },
    "lanes": {
      "lane_id": {
        "shape": [[100.0, 200.0], [300.0, 200.0]],
        "length_m": 200.0
      }
    },
    "source": "live"
  }
}
```

不带 `scene` 参数时只读取当前场景，不切换。切换后状态先变为 `ready`，再调用：

```text
GET /api/control?action=start
```

## 3. 停止仿真

请求：

```text
GET /api/control?action=stop
```

返回的 `state.status` 最终为 `stopped`，SUMO 和 TraCI 连接关闭，API 进程保留。
要再次仿真时重新运行 `start_t3_map.bat`。

完整控制动作：

```text
GET /api/control?action=start
GET /api/control?action=pause
GET /api/control?action=resume
GET /api/control?action=stop
```

## 4. Pydantic 版本统一

统一版本：`pydantic==2.12.5`。

v4 仓库当前使用 `2.10.6`。当前基线使用 `fastmcp==2.12.5`，其依赖要求
`pydantic>=2.11.7`，因此不能把当前基线降到 `2.10.6`。

v4 需要修改依赖并重建环境：

```bat
python -m pip install --upgrade "pydantic==2.12.5"
python -m pip check
```

并确认 `requirements.txt` 或 `pyproject.toml` 明确写入：

```text
pydantic==2.12.5
```

验证：

```bat
.venv\Scripts\python.exe -c "import pydantic, mcp, fastmcp; print(pydantic.__version__)"
```

不要在 v4 与原基线上共用一个已经安装好的 `.venv`；每个仓库按自己的锁文件重建环境。
