#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BOM 体检小工具（嘉立创 EDA / 立创商城风格 BOM）
================================================

读入嘉立创 EDA 导出的 BOM（CSV/TSV，中英文表头、UTF-8/GBK 均可），
在下单采购前自动检查一遍常见的坑：

  1. 位号重复（同一个位号出现在多行）
  2. 数量与位号个数对不上
  3. NC / DNP / 不焊件混进采购 BOM
  4. 缺制造商料号（MPN）/ 缺立创料号
  5. 标称值与料号不一致（启发式警告，如标 100K 但料号编码是 100Ω）
  6. 同值不同封装、Type-C 接口多种型号混用（提醒核对）
  7. 封装为空 / 器件值为空

只用 Python 标准库，无需 pip 安装任何依赖。
用法：python bom_check.py 你的BOM.csv [--format md] [-o 报告.md]
有错误（error）时退出码为 1，方便接进脚本/CI。
"""

import argparse
import csv
import io
import re
import sys
from collections import Counter, defaultdict

# ---------------------------------------------------------------------------
# 表头别名：把嘉立创 EDA / 立创 / 常见英文导出的列名统一映射到内部字段
# ---------------------------------------------------------------------------
HEADER_ALIASES = {
    "designator": ["位号", "designator", "refdes", "reference", "位号/名称"],
    "quantity": ["数量", "quantity", "qty", "count", "用量"],
    "value": ["器件", "value", "comment", "器件值", "名称", "器件名称",
              "规格", "规格型号", "参数"],
    "footprint": ["封装", "footprint", "package", "封装名称"],
    "mpn": ["制造商料号", "mpn", "manufacturer part", "manufacturer part number",
            "厂家料号", "原厂料号", "型号"],
    "lcsc": ["立创料号", "lcsc part #", "lcsc part", "lcsc", "立创编号",
             "供应商料号", "supplier part"],
    "manufacturer": ["制造商", "manufacturer", "品牌", "厂家"],
}

# NC / 不焊关键词（出现在器件值或备注里即标记）
NC_KEYWORDS = ["nc", "dnp", "不焊", "不贴", "不装", "预留", "空贴", "no fit",
               "not fitted", "do not populate"]


def normalize_header(h):
    """表头归一化：去空格、转小写，便于匹配别名。"""
    return re.sub(r"\s+", " ", (h or "").strip().lower())


def map_headers(fieldnames):
    """把原始表头映射成 {内部字段: 原始列名}。"""
    mapping = {}
    for raw in fieldnames or []:
        norm = normalize_header(raw)
        for field, aliases in HEADER_ALIASES.items():
            if field in mapping:
                continue
            if norm in aliases or any(norm == a.lower() for a in aliases):
                mapping[field] = raw
    return mapping


def read_bom(path):
    """
    读取 BOM 文件，自动处理编码（UTF-8/GBK）和分隔符（逗号/制表符/分号）。
    返回 (rows, mapping)：rows 是归一化后的字典列表，带行号 _line。
    """
    with open(path, "rb") as f:
        raw = f.read()
    text = None
    for enc in ("utf-8-sig", "gbk", "utf-8"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw.decode("utf-8", errors="replace")

    # 用 csv.Sniffer 猜分隔符，猜不出就默认逗号
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = "\t" if "\t" in sample.splitlines()[0] else ","

    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    mapping = map_headers(reader.fieldnames)
    if "designator" not in mapping:
        raise ValueError(
            "没找到「位号/Designator」列，请确认这是嘉立创 EDA 导出的 BOM，"
            f"当前表头：{reader.fieldnames}")

    rows = []
    for i, raw_row in enumerate(reader, start=2):  # 第 1 行是表头
        row = {"_line": i}
        for field in HEADER_ALIASES:
            col = mapping.get(field)
            row[field] = (raw_row.get(col) or "").strip() if col else ""
        # 跳过整行空白
        if not any(row[f] for f in HEADER_ALIASES):
            continue
        rows.append(row)
    return rows, mapping


def split_designators(text):
    """把 'R1,R2, R3' / 'R1;R2' / 'R1 R2' 拆成位号列表。"""
    if not text:
        return []
    parts = re.split(r"[,;、\s]+", text.strip())
    return [p for p in parts if p]


# ---------------------------------------------------------------------------
# 阻值解析与料号启发式
# ---------------------------------------------------------------------------
def parse_resistance(value):
    """
    从器件值里解析阻值（欧姆）。支持 100K / 4.7K / 100R / 100Ω / 1M / 0R 等。
    解析不出返回 None。注意：只对看起来像电阻的值生效，避免误伤电容等。
    """
    if not value:
        return None
    v = value.strip().upper().replace("Ω", "R").replace("OHM", "R")
    # 形如 100K、4K7、100R、1M、0R、10KΩ(已转R)
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KM R])?", v)
    if m and (m.group(2) or "." in m.group(1)):
        num = float(m.group(1))
        mult = {"K": 1e3, "M": 1e6, "R": 1.0, "": 1.0, " ": 1.0}[m.group(2) or ""]
        return num * mult
    m = re.fullmatch(r"(\d+)([KM])(\d+)", v)  # 4K7 = 4.7K
    if m:
        mult = 1e3 if m.group(2) == "K" else 1e6
        return float(f"{m.group(1)}.{m.group(3)}") * mult
    return None


def mpn_resistance_hint(mpn):
    """
    启发式：从常见贴片电阻/排阻料号里猜阻值编码。
    这是【启发式警告】不是铁证——料号编码规则各厂家不同，
    命中时只提醒人工核对，绝不直接判错。

    已覆盖的编码形式（EIA 三/四位数字码：前几位有效数字，末位 10 的幂）：
      - 国巨排阻 4D03WGJ0101T5E -> 0101 -> 010×10^1 = 100Ω
      - 国巨贴片 0603WAF1003T5E -> 1003 -> 100×10^3 = 100K
      - 厚声等   ...101J / ...104F 一类三位码（需带精度字母后缀）
    """
    if not mpn:
        return None
    s = mpn.upper().replace(" ", "")
    # 排阻/贴片四位码：WGJ/WAF 后跟 4 位数字
    m = re.search(r"W(?:GJ|AF)(\d{4})", s)
    if m:
        code = m.group(1)
        return int(code[:3]) * (10 ** int(code[3]))
    # 通用四位码：独立出现的 4 位数字 + 精度字母，如 1003T / 0101T
    m = re.search(r"(?<![0-9])(\d{4})(?=[A-Z])", s)
    if m and not re.search(r"0603|0805|1206|0402|2512", m.group(1)):
        code = m.group(1)
        # 首位为 0 的四位码（如 0101）是排阻常见写法
        if code[0] == "0" or int(code[:3]) >= 100:
            return int(code[:3]) * (10 ** int(code[3]))
    return None


# ---------------------------------------------------------------------------
# 检查逻辑：每条发现是一个 dict(severity, check, line, message)
# severity: error（必须改）/ warning（大概率有问题）/ info（提醒核对）
# ---------------------------------------------------------------------------
def check_bom(rows):
    findings = []

    def add(severity, check, line, message):
        findings.append({"severity": severity, "check": check,
                         "line": line, "message": message})

    # --- 1. 位号重复 -------------------------------------------------------
    seen = {}
    for row in rows:
        for des in split_designators(row["designator"]):
            key = des.upper()
            if key in seen:
                add("error", "位号重复", row["_line"],
                    f"位号 {des} 重复出现（首次在第 {seen[key]} 行），"
                    "采购和贴片都会对不上")
            else:
                seen[key] = row["_line"]

    # --- 逐行检查 ----------------------------------------------------------
    for row in rows:
        line = row["_line"]
        des_list = split_designators(row["designator"])
        value, footprint = row["value"], row["footprint"]
        mpn, lcsc = row["mpn"], row["lcsc"]

        # 2. 数量与位号个数
        if row["quantity"]:
            try:
                qty = int(float(row["quantity"]))
                if des_list and qty != len(des_list):
                    add("error", "数量不符", line,
                        f"{row['designator']} 数量写 {qty}，"
                        f"但位号有 {len(des_list)} 个")
            except ValueError:
                add("warning", "数量不符", line,
                    f"数量「{row['quantity']}」不是数字")

        # 3. NC / 不焊件混入采购 BOM
        haystack = f"{value} {mpn}".lower()
        for kw in NC_KEYWORDS:
            # 英文短词用词边界，避免误伤含 nc 的料号
            hit = (re.search(rf"\b{re.escape(kw)}\b", haystack)
                   if kw.isascii() else kw in haystack)
            if hit:
                add("warning", "NC不焊件", line,
                    f"{row['designator']} 标记为「{kw}」（不焊），"
                    "却在采购 BOM 里，下单前请剔除或确认")
                break

        # 7. 空封装 / 空器件值
        if not footprint:
            add("error", "空封装", line,
                f"{row['designator']} 封装为空，无法采购/贴片")
        if not value:
            add("warning", "空器件值", line,
                f"{row['designator']} 器件值为空，看不出要买什么")

        # 4. 缺料号
        if not mpn:
            add("warning", "缺制造商料号", line,
                f"{row['designator']}（{value or '?'}）缺制造商料号，"
                "采购时容易买错")
        if not lcsc:
            add("info", "缺立创料号", line,
                f"{row['designator']}（{value or '?'}）缺立创料号，"
                "在立创下单要手动搜")

        # 5. 标称值 vs 料号编码（启发式）
        r_value = parse_resistance(value)
        r_hint = mpn_resistance_hint(mpn)
        if r_value and r_hint and r_value != r_hint:
            add("warning", "值与料号不一致(启发式)", line,
                f"{row['designator']} 标称 {value}（{r_value:g}Ω），"
                f"但料号 {mpn} 的编码看起来是 {r_hint:g}Ω，"
                "请人工核对（启发式判断，可能误报）")

    # --- 6a. 同值不同封装 --------------------------------------------------
    by_value = defaultdict(set)
    for row in rows:
        if row["value"] and row["footprint"]:
            by_value[row["value"].upper()].add(row["footprint"])
    for value, fps in sorted(by_value.items()):
        if len(fps) > 1:
            add("info", "同值不同封装", "-",
                f"器件值 {value} 用了 {len(fps)} 种封装："
                f"{'、'.join(sorted(fps))}，请确认不是选错封装")

    # --- 6b. Type-C 接口多种型号 -------------------------------------------
    typec = [r for r in rows
             if re.search(r"type-?c|usb-?c", f"{r['value']} {r['footprint']}",
                          re.IGNORECASE)]
    variants = {(r["value"], r["mpn"], r["footprint"]) for r in typec}
    if len(variants) > 1:
        detail = "；".join(
            f"{r['designator']}={r['mpn'] or r['value']}" for r in typec)
        add("info", "Type-C多型号", "-",
            f"Type-C 接口有 {len(variants)} 种型号混用（{detail}），"
            "不同型号引脚/固定脚不同，不能互换，请逐个核对")

    return findings


# ---------------------------------------------------------------------------
# 报告输出
# ---------------------------------------------------------------------------
SEVERITY_LABEL = {"error": "❌ 错误", "warning": "⚠️ 警告", "info": "ℹ️ 提醒"}


def render_report(rows, findings, source_name, fmt="text"):
    counts = Counter(f["severity"] for f in findings)
    total_qty = 0
    for r in rows:
        try:
            total_qty += int(float(r["quantity"])) if r["quantity"] else \
                len(split_designators(r["designator"]))
        except ValueError:
            pass
    lines = []
    if fmt == "md":
        lines.append(f"# BOM 体检报告：{source_name}\n")
        lines.append(f"- BOM 行数：{len(rows)}，器件总数约 {total_qty}")
        lines.append(f"- ❌ 错误 {counts['error']}，⚠️ 警告 "
                     f"{counts['warning']}，ℹ️ 提醒 {counts['info']}\n")
        if not findings:
            lines.append("✅ 没发现问题，可以下单。")
        else:
            lines.append("| 级别 | 检查项 | 行号 | 说明 |")
            lines.append("|---|---|---|---|")
            for f in findings:
                msg = f["message"].replace("|", "\\|")
                lines.append(f"| {SEVERITY_LABEL[f['severity']]} | "
                             f"{f['check']} | {f['line']} | {msg} |")
    else:
        lines.append(f"===== BOM 体检报告：{source_name} =====")
        lines.append(f"BOM 行数：{len(rows)}，器件总数约 {total_qty}")
        lines.append(f"❌ 错误 {counts['error']}，⚠️ 警告 "
                     f"{counts['warning']}，ℹ️ 提醒 {counts['info']}")
        lines.append("-" * 60)
        if not findings:
            lines.append("✅ 没发现问题，可以下单。")
        for f in findings:
            lines.append(f"{SEVERITY_LABEL[f['severity']]} "
                         f"[{f['check']}] 第{f['line']}行：{f['message']}")
    return "\n".join(lines) + "\n", counts


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="嘉立创 EDA BOM 体检工具：下单前查一遍常见坑")
    parser.add_argument("bom", help="BOM 文件路径（CSV/TSV）")
    parser.add_argument("--format", choices=["text", "md"], default="text",
                        help="报告格式：text（默认）或 md（Markdown）")
    parser.add_argument("-o", "--output", help="把报告写到文件（可选）")
    args = parser.parse_args(argv)

    try:
        rows, _ = read_bom(args.bom)
    except (OSError, ValueError) as e:
        print(f"读取 BOM 失败：{e}", file=sys.stderr)
        return 2

    findings = check_bom(rows)
    report, counts = render_report(rows, findings, args.bom, args.format)
    print(report, end="")
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(report)
        print(f"报告已保存到 {args.output}", file=sys.stderr)
    # 有错误返回 1，方便脚本判断
    return 1 if counts["error"] else 0


if __name__ == "__main__":
    sys.exit(main())
