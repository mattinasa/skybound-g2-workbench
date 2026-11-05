# T3 实时地图

## 启动实时数据

在项目根目录运行：

```bat
.venv\Scripts\python.exe t3_live_server.py --loop
```

数据接口：

- `GET /api/health`
- `GET /api/scene`
- `GET /api/state`
- `GET /api/control?action=start|pause|resume`

## 启动前端

```bat
cd frontend\t3-map
npm install
npm run dev
```

打开 `http://127.0.0.1:5180`。

## 当前契约

前端只消费以下字段：

- `scene.lanes[].shape`：道路折线；
- `vehicles[]`：车辆坐标、速度、朝向；
- `traffic_lights[]`：信号相位和红黄绿状态；
- `time_s`、`status`：仿真时间与运行状态。

指标数字由后台/其他模块计算，地图不自行定义平均速度口径。
