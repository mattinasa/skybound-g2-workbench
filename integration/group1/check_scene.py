import os
import sys
import csv
import glob
import json
import xml.etree.ElementTree as ET

# ==========================================
# 初始化错误计数器与错误详情列表
# ==========================================
global_error_count = 0
error_items = [] # 用于收集机器能看懂的 JSON 错误详情

def validate_scenario(cfg_file):
    global global_error_count
    print(f"\n📦 开始校验场景配置：{cfg_file}")
    print("-" * 30)

    # 1. 解析配置文件，动态找出它对应的 net 和 rou
    try:
        cfg_tree = ET.parse(cfg_file)
        cfg_root = cfg_tree.getroot()
        net_file = cfg_root.find(".//net-file").get("value")
        route_file = cfg_root.find(".//route-files").get("value")
        
        if not os.path.exists(net_file):
            msg = f"配置引用的路网 {net_file} 不存在！"
            print(f"❌ 错误：{msg}")
            global_error_count += 1
            error_items.append({"file": cfg_file, "message": msg})
            return
        if not os.path.exists(route_file):
            msg = f"配置引用的车流 {route_file} 不存在！"
            print(f"❌ 错误：{msg}")
            global_error_count += 1
            error_items.append({"file": cfg_file, "message": msg})
            return
        print(f"✅ 配置文件解析成功！对应路网: {net_file}，对应车流: {route_file}")
    except Exception as e:
        msg = f"配置文件解析失败: {e}"
        print(f"❌ {msg}")
        global_error_count += 1
        error_items.append({"file": cfg_file, "message": msg})
        return

    # 2. 解析路网，获取真实道路
    edge_ids = []
    try:
        net_tree = ET.parse(net_file)
        for edge in net_tree.getroot().findall("edge"):
            e_id = edge.get("id")
            if ":" not in e_id: 
                edge_ids.append(e_id)
        print(f"✅ 路网 ({net_file}) 解析成功，包含 {len(edge_ids)} 条真实道路。")
    except Exception as e:
        msg = f"路网解析失败: {e}"
        print(f"❌ {msg}")
        global_error_count += 1
        error_items.append({"file": net_file, "message": msg})
        return

    # 3. 解析车流，核对 ID
    try:
        rou_tree = ET.parse(route_file)
        flows = rou_tree.getroot().findall("flow")
        for flow in flows:
            flow_id = flow.get("id")
            from_edge = flow.get("from")
            to_edge = flow.get("to")
            
            print(f" 检查车流 [{flow_id}]")
            if from_edge not in edge_ids:
                msg = f"车流 [{flow_id}] 起点 '{from_edge}' 在路网中找不到！"
                print(f"  ❌ 致命错误：{msg}")
                global_error_count += 1
                error_items.append({"file": route_file, "message": msg})
            if to_edge and to_edge not in edge_ids:
                msg = f"车流 [{flow_id}] 终点 '{to_edge}' 在路网中找不到！"
                print(f"  ❌ 致命错误：{msg}")
                global_error_count += 1
                error_items.append({"file": route_file, "message": msg})
    except Exception as e:
        msg = f"车流解析失败: {e}"
        print(f"❌ {msg}")
        global_error_count += 1
        error_items.append({"file": route_file, "message": msg})

# ==========================================
# 主程序入口（支持传参或自动扫描当前目录）
# ==========================================
print("🔍 开始校验场景包...\n")

if len(sys.argv) > 1:
    # 如果传了参数，就只查指定的那个
    target_cfg = sys.argv[1]
    if os.path.exists(target_cfg):
        validate_scenario(target_cfg)
    else:
        print(f"❌ 找不到传入的配置文件：{target_cfg}")
        global_error_count += 1
        error_items.append({"file": target_cfg, "message": "文件不存在"})
else:
    # 如果没传参数，自动找当前目录下所有的 .sumocfg 文件
    cfg_files = glob.glob("*.sumocfg")
    if not cfg_files:
        print("⚠️ 当前目录下没有找到任何 .sumocfg 文件！")
    else:
        print(f"发现 {len(cfg_files)} 个场景配置，开始逐一校验...")
        for cfg in cfg_files:
            validate_scenario(cfg)

# ==========================================
# 4. CSV 校验
# ==========================================
csv_file = "demand.csv"
if os.path.exists(csv_file):
    print("\n📊 开始检查 CSV 需求文件 (demand.csv)...")
    required_columns = ["from_edge", "to_edge", "begin_s", "end_s", "vehs_per_hour"]
    try:
        with open(csv_file, mode='r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            if reader.fieldnames != required_columns:
                msg = "CSV表头不符合规范"
                print(f"❌ 错误：{msg}")
                global_error_count += 1
                error_items.append({"file": csv_file, "message": msg})
            else:
                print("✅ CSV表头格式正确。")
    except Exception as e:
        msg = f"CSV 读取异常: {e}"
        print(f"❌ {msg}")
        global_error_count += 1
        error_items.append({"file": csv_file, "message": msg})

# ==========================================
# 最终总结与 JSON 输出
# ==========================================
print("\n" + "=" * 40)

# 构建传给后台的 JSON 数据
result_data = {
    "status": "error" if global_error_count > 0 else "success",
    "errors": global_error_count,
    "items": error_items
}

# 打印给机器看的 JSON（后台直接抓取这一行）
print(json.dumps(result_data, ensure_ascii=False))

# 打印给人看的总结，并设置退出码
if global_error_count > 0:
    print(f"\n🚨 校验未通过：共发现 {global_error_count} 个错误！")
    print("请根据上方带有 ❌ 的日志进行修复。")
    print("=" * 40)
    sys.exit(1)  # 校验失败，退出码为 1
else:
    print("\n🎉 校验完美通过：所有场景及文件合法，未发现错误！")
    print("=" * 40)
    sys.exit(0)  # 校验成功，退出码为 0