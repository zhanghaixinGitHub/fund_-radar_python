"""资源日报中的调度、用量和物理占用摘要。所有表格都可由同名的统计文件复算。"""

from app.services.fund_daily_resource_files import LABELS
from app.services.fund_daily_storage import MIB

CATEGORIES = {"java": "启动包", "runtime_logs": "日志与运行辅助文件", "inputs": "预测输入",
              "originals": "本轮原件", "results": "分析结果", "logs": "本轮日志", "other_run_files": "其他运行文件"}


def mib(value):
    if value is None:
        return "缺测"
    if 0 < abs(value) < MIB / 100:
        return f"{value:,} 字节"
    return f"{value / MIB:,.2f} MiB"


def dispatch(data):
    rows = data.get("execution", {})
    if not rows:
        return []
    paused = [code for code, r in rows.items() if r["dispatch"] == "PAUSED"]
    lines = []
    if paused:
        lines.append("、".join(paused) + " 在计划时刻已暂停，不计作普通交易日样本。")
    for code, row in rows.items():
        if row["dispatch"] != "PAUSED":
            lines.append(f"{code} 调度状态 {row['dispatch']}，派发 {row['count']} 次，"
                         + ("结束待核。" if row["stop"] == "UNCONFIRMED" else f"结束状态 {row['stop']}。"))
    return lines


def token_details(u):
    lines = []
    roles = u["by_role"]
    for key, label in [("scheduled", "主会话"), ("child", "单独计入的子会话"),
                       ("included_child", "已由父级汇总的子会话，排除重复"),
                       ("manual", "独立重跑主会话"), ("manual_child", "独立重跑子会话"),
                       ("unknown", "归属待核"), ("other", "其他会话")]:
        row = roles.get(key)
        if row and row["events"]:
            lines.append(f"- {label} {row['total_tokens']:,} Token")
    for model, counts in sorted(u.get("by_model", {}).items()):
        lines.append(f"- 定时整轮按日志模型分组，{model} 共 {counts['total_tokens']:,} Token")
    if not u["include_other"]:
        lines.append("本次未扫描其他会话。未绑定的人工操作、其他工具和费用不在本表。")
    lines.append("输入含缓存，输出含推理。记录条数不代表请求次数。日志可能晚到，观察值不能作为实时硬上限。")
    if u["scheduled"]["total_tokens"] > 1_000_000:
        lines.append("已高于三只普通日合计 100 万的观察目标。没有自动降模型或更改验收。")
    return lines


def disk_lines(data):
    disk, net = data["latest"], data["delta"]
    lines = ["", "## 磁盘采样", "", f"D 盘剩余 {disk['free'] / MIB / 1024:,.2f} GiB。"
             "1 MiB 为 1,048,576 字节。净变化允许为负。", "",
             "| 选定范围 | 文件数 | 逻辑长度 | 已分配空间 | 区间分配净变化 |", "|---|---:|---:|---:|---:|"]
    comparable = net["sample_net"] is not None
    start = data.get("comparable_first", data["first"])["buckets"] if comparable else {}
    for name in sorted(disk["buckets"].keys() | start.keys()):
        groups = disk["buckets"].get(name, {})
        first = start.get(name, {})
        for key in sorted(groups.keys() | first.keys()):
            row = groups.get(key, {"files": 0, "logical": 0, "allocated": 0})
            label = LABELS.get(name, name)
            if name == "runtime":
                label = CATEGORIES[key]
            elif key in CATEGORIES and key != name:
                label += " · " + CATEGORIES[key]
            growth = None
            if comparable and "allocated" in row:
                growth = row["allocated"] - first.get(key, {}).get("allocated", 0)
            lines.append(f"| {label} | {row['files']:,} | {mib(row['logical'])} | {mib(row.get('allocated'))} "
                         f"| {mib(growth)} |")
    if disk.get("session_scope") and disk.get("sessions") is not None:
        row = disk["sessions"]
        lines.append(f"| 已绑定的会话文件 | {row['files']} | {mib(row['logical'])} | {mib(row['allocated'])} "
                     f"| {mib(net['sessions_net'])} |")
    else:
        lines.extend(["", "未取得可归属的会话文件样本。"])
    if early := data.get("before_comparable"):
        lines.extend(["", f"最早采样为 {data['first']['at']}。至 {early['to']} 的项目净增缺测，"
                      "保留原始首点，只从同范围首次完整采样开始计量。"])
    if net["from"]:
        scope = "可比项目文件" if net["sessions_net"] is None else "可比项目文件和已绑定会话"
        lines.extend(["", f"采样区间 {net['from']} 至 {net['to']}。整盘净变化 **{mib(net['drive_net'])}**，"
                      f"{scope}净变化 **{mib(net['accounted_net'])}**，"
                      f"未归因差额 **{mib(net['unassigned'])}**。"])
    else:
        lines.extend(["", "尚无两个可比的采样点，净增缺测。"])
    if disk.get("absent"):
        lines.append("本次未找到的目录有" + "、".join(LABELS[n] for n in disk["absent"]) + "。")
    if disk.get("remaining_shards"):
        lines.append(f"已列出但本次未核完的分区有 {disk['remaining_shards']} 个。未核部分保留缺测。")
    for name, stats in disk.get("temporary_directories", {}).items():
        unit = "用例目录" if name == "tests" else "顶层目录"
        lines.append(f"{LABELS[name]}已查看的当日{unit}，抽中 {stats['selected']} 个，"
                     f"未抽中 {stats['skipped']} 个。")
    lines.extend(["", f"按文件身份去重。此次复用 {disk['reused_partitions']} 个未变分区，"
                  f"额外检查 {disk['entries_checked']:,} 个目录项、{disk['files_checked']:,} 个文件的元数据。",
                  "覆盖当天三只基金的原批次、已绑定重跑、运行目录、部分日志及缓存。"
                  "共享区与原件核固定 00 样本和当天新建对象。临时区只查当天新建的顶层项。"
                  "开发暂存按目录、测试暂存按批次内的用例目录固定抽样约十六分之一，"
                  "另外计入直接文件，不推算其余目录的占用。"
                  "未覆盖的历史目录、其他测试路径、盘内其他应用、会话范围变化和采样时差都可能进入差额。"
                  "不能据此判断全盘每天增长量或可释放空间。"])
    if net.get("accounted_net") is not None and net["accounted_net"] > 100 * MIB:
        lines.append("可比范围的净增已超过普通日 100 MiB 观察值。按上表核对增长来源。")
    return lines


def infrastructure(data):
    infra = data.get("infrastructure")
    if not infra:
        return ["", "本次未采集数据库和虚拟盘。"]
    sample, diff = infra["latest"], infra["delta"]
    lines = ["", "## 数据库与虚拟盘", "",
             "| 业务库 | 表数 | 库内大小 | 库内变化 | 表变化 | 索引变化 | 其他变化 |",
             "|---|---:|---:|---:|---:|---:|---:|"]
    for role, label in (("python", "Python"), ("java", "Java")):
        row = sample["databases"][role]
        delta = diff["databases"][role]
        sizes = " | ".join(mib(delta[k + "_delta_bytes"]) for k in ("logical", "table", "index", "other"))
        n = len(row["tables"]) if row.get("tables") else "缺测"
        lines.append(f"| {label} | {n} | {mib(row['logical_bytes'])} | {sizes} |")
    lines.extend(["", f"共用虚拟盘已分配 {mib(sample['virtual_disk'].get('allocated_bytes'))}，"
                  f"其中 D 盘区间变化 {mib(diff['physical_d_delta_bytes'])}。"
                  "库内统计和虚拟盘分开展示。共用盘无法按基金拆分，未从未归因差额扣除。"])
    return lines
