import os
import sys
import csv
import xml.etree.ElementTree as ET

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
    print("=" * 40)
    sys.exit()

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
            else:
                print("✅ CSV表头格式正确。")
                row_num = 1
                for row in reader:
                    row_num += 1
                    from_e = row["from_edge"]
                    to_e = row["to_edge"]
                    
                    try:
                        flow_val = float(row["vehs_per_hour"])
                    except ValueError:
                        print(f"  ❌ 第 {row_num} 行：流量数值格式错误。")
                        error_count += 1
                        continue
                        
                    if from_e not in edge_ids:
                        print(f"  ❌ 第 {row_num} 行：起点 '{from_e}' 不存在于路网。")
                        error_count += 1
                    if to_e not in edge_ids:
                        print(f"  ❌ 第 {row_num} 行：终点 '{to_e}' 不存在于路网。")
                        error_count += 1
                    if flow_val < 0:
                        print(f"  ❌ 第 {row_num} 行：流量不能为负数 (当前值: {flow_val})。")
                        error_count += 1
                print(f"✅ CSV 数据检查完毕，共扫描 {row_num - 1} 条记录。")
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
print("=" * 40)