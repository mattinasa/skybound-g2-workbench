import json
import os
import sys
import csv
import xml.etree.ElementTree as ET

# Windows 下被 subprocess 调用时 stdout 是 cp936 管道，本脚本又要输出 emoji
# （🔍/❌），GBK 编不了会直接 UnicodeEncodeError 退出 1——看起来像"校验失败"，
# 其实是脚本没跑完。统一按 UTF-8 输出，调用方也用 UTF-8 解码。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

# 工作台/后台调用时需要机器可读的结果，这里非侵入地记录所有输出，
# 末尾再筛出 ❌ 行生成结构化 JSON（不改变原有校验逻辑与提示文案）。
_captured: list[str] = []
_origin_print = print


def _tee_print(*args, **kwargs):
    _captured.append(" ".join(str(a) for a in args))
    _origin_print(*args, **kwargs)


print = _tee_print  # noqa: A001


def _finish() -> None:
    """统一收尾：先输出机器可读 JSON，再给中文总结并设置退出码。

    所有退出路径都必须走这里，否则最严重的错误（文件缺失）反而拿不到 JSON。
    """
    items = [line.strip() for line in _captured if line.strip().startswith("❌")]
    print(
        json.dumps(
            {
                "status": "error" if error_count > 0 else "success",
                "errors": error_count,
                "items": items,
                "checked_file": custom_file,
            },
            ensure_ascii=False,
        )
    )
    print("=" * 40)
    if error_count > 0:
        sys.exit(1)
    sys.exit(0)


print("🔍 开始校验单路口场景包...\n")

# ==========================================
# 初始化错误计数器
# ==========================================
error_count = 0

# 参数解析：支持通过命令行指定要校验的特定文件
custom_file = sys.argv[1] if len(sys.argv) > 1 else None

cfg_file = "single.sumocfg"
net_file = "single.net.xml"
rou_file = "single.rou.xml"
csv_file = "demand.csv"

if custom_file:
    print(f"提示：当前正在校验指定文件 -> {custom_file}")
    if custom_file.endswith(".sumocfg"):
        cfg_file = custom_file
    elif custom_file.endswith(".net.xml"):
        net_file = custom_file
    elif custom_file.endswith(".rou.xml"):
        rou_file = custom_file
    elif custom_file.endswith(".csv"):
        csv_file = custom_file
print("-" * 30)

# 1. 基础检查：核心文件必须存在
# 单文件模式（传了 custom_file）只校验该文件本身。
# 否则在 bad_cases 目录下会把"缺 single.sumocfg"当成目标错误报出来，
# 掩盖真正要测的错误（例如车流引用了不存在的道路）。
if custom_file:
    files_to_check = [custom_file]
else:
    files_to_check = [cfg_file, net_file, rou_file]

for file in files_to_check:
    if os.path.exists(file):
        print(f"✅ 找到文件：{file}")
    else:
        print(f"❌ 严重错误：缺失核心文件 {file}，请检查！")
        error_count += 1

# 如果连核心文件都没找全，直接打出总结并退出程序
if error_count > 0 and not all(os.path.exists(f) for f in files_to_check):
    print("\n" + "=" * 40)
    print(f"❌ 校验失败：发现 {error_count} 个严重缺失错误，程序终止！")
    _finish()

print("-" * 30)

# 2. 检查配置文件 (.sumocfg) 及其引用的资源是否存在
try:
    cfg_tree = ET.parse(cfg_file)
    cfg_root = cfg_tree.getroot()
    net_file_in_cfg = cfg_root.find(".//net-file").get("value")
    route_file_in_cfg = cfg_root.find(".//route-files").get("value")
    
    if not os.path.exists(net_file_in_cfg):
        print(f"❌ 错误：配置文件中引用的路网文件 '{net_file_in_cfg}' 不存在！")
        error_count += 1
    else:
        print(f"✅ 配置文件校验通过！引用的路网: {net_file_in_cfg} 存在。")
        
except Exception as e:
    print(f"❌ 配置文件解析失败，语法错误: {e}")
    error_count += 1

print("-" * 30)

# 3. 检查路网文件 (.net.xml) 并提取有效道路 ID
edge_ids = []
try:
    net_tree = ET.parse(net_file)
    for edge in net_tree.getroot().findall("edge"):
        e_id = edge.get("id")
        if ":" not in e_id: 
            edge_ids.append(e_id)
    print(f"✅ 路网解析成功！共发现 {len(edge_ids)} 条真实道路。")
    print(f"   有效道路 ID 列表: {edge_ids}")
except Exception as e:
    print(f"❌ 路网解析失败: {e}")
    error_count += 1

print("-" * 30)

# 4. 检查车流文件 (.rou.xml) 中的起终点合法性
try:
    rou_tree = ET.parse(rou_file)
    flows = rou_tree.getroot().findall("flow")
    
    for flow in flows:
        flow_id = flow.get("id")
        from_edge = flow.get("from")
        to_edge = flow.get("to")
        
        print(f"检查车流 [{flow_id}] ...")
        if from_edge in edge_ids:
            print(f"  ✅ 起点 '{from_edge}' 存在。")
        else:
            print(f"  ❌ 致命错误：起点 '{from_edge}' 在路网中找不到！")
            error_count += 1
            
        if to_edge:
            if to_edge in edge_ids:
                print(f"  ✅ 终点 '{to_edge}' 存在。")
            else:
                print(f"  ❌ 致命错误：终点 '{to_edge}' 在路网中找不到！")
                error_count += 1
except Exception as e:
    print(f"❌ 车流解析失败: {e}")
    error_count += 1

print("-" * 30)

# 5. 检查 CSV 需求文件 (.csv) 的字段和合法性
if os.path.exists(csv_file):
    print(f"📊 开始检查 CSV 需求文件 ({csv_file})...")
    required_columns = ["from_edge", "to_edge", "begin_s", "end_s", "vehs_per_hour"]
    
    try:
        with open(csv_file, mode='r', encoding='utf-8') as f:
            reader = csv.DictReader(f)

            if reader.fieldnames != required_columns:
                print(f"❌ 错误：CSV表头不符合规范，应为 {required_columns}，实际为 {reader.fieldnames}")
                error_count += 1
                # 表头错了也要把数据行查完：否则用户先修好表头再跑一次，
                # 才会看到"流量为负"之类的行级错误，一次只报一个问题。
                print("   （表头不正确，仍按列顺序继续检查数据，以便一次报全所有问题）")
                data_rows = [
                    (line_no, dict(zip(required_columns, cells)))
                    for line_no, cells in enumerate(csv.reader(f), start=2)
                    if any(cell.strip() for cell in cells)
                ]
            else:
                print("✅ CSV表头格式正确。")
                data_rows = [
                    (line_no, row)
                    for line_no, row in enumerate(reader, start=2)
                ]

            for line_no, row in data_rows:
                from_e = (row.get("from_edge") or "").strip()
                to_e = (row.get("to_edge") or "").strip()

                try:
                    flow_val = float(row["vehs_per_hour"])
                except (TypeError, ValueError):
                    print(f"  ❌ 第 {line_no} 行：流量数值格式错误。")
                    error_count += 1
                    continue

                if from_e not in edge_ids:
                    print(f"  ❌ 第 {line_no} 行：起点 '{from_e}' 不存在于路网。")
                    error_count += 1
                if to_e not in edge_ids:
                    print(f"  ❌ 第 {line_no} 行：终点 '{to_e}' 不存在于路网。")
                    error_count += 1
                if flow_val < 0:
                    print(f"  ❌ 第 {line_no} 行：流量不能为负数 (当前值: {flow_val})。")
                    error_count += 1
            print(f"✅ CSV 数据检查完毕，共扫描 {len(data_rows)} 条记录。")
    except Exception as e:
        print(f"❌ CSV 文件读取异常: {e}")
        error_count += 1
else:
    print(f"⚠️ 未找到 {csv_file}，跳过 CSV 检查。")


# ==========================================
# 最终总结阶段
# ==========================================
print("\n" + "=" * 40)
if error_count > 0:
    print(f"🚨 校验未通过：共发现 {error_count} 个错误！")
    print("请根据上方带有 ❌ 的日志进行修复。")
else:
    print("🎉 校验完美通过：所有文件合法，未发现错误！")
_finish()