#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BOM 体检工具测试：跑 3 个样例 BOM，断言预期发现。
用法：在 bom-checker 目录下运行  python tests/run_tests.py
全部通过退出码 0，有失败退出码 1。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import bom_check  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
failures = []


def check_case(name, filename, expect):
    """
    expect: dict，键为检查项名称，值为至少应出现的次数（0 表示不应出现）。
    """
    rows, _ = bom_check.read_bom(os.path.join(HERE, filename))
    findings = bom_check.check_bom(rows)
    from collections import Counter
    got = Counter(f["check"] for f in findings)
    print(f"\n--- {name}（{filename}）---")
    report, counts = bom_check.render_report(rows, findings, filename)
    print(report, end="")
    for check_name, min_count in expect.items():
        actual = got.get(check_name, 0)
        ok = (actual == 0) if min_count == 0 else (actual >= min_count)
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] {check_name}: 期望"
              f"{'不出现' if min_count == 0 else f'≥{min_count}'}，实际 {actual}")
        if not ok:
            failures.append(f"{name}/{check_name}")
    return counts


def main():
    # 用例 1：干净 BOM，不应有任何错误/警告
    c1 = check_case("干净BOM", "bom_clean.csv", {
        "位号重复": 0, "数量不符": 0, "NC不焊件": 0,
        "缺制造商料号": 0, "空封装": 0, "值与料号不一致(启发式)": 0,
    })
    if c1["error"] or c1["warning"]:
        failures.append("干净BOM 不应有 error/warning")

    # 用例 2：经典坑全集
    check_case("经典坑BOM", "bom_pitfalls.csv", {
        "位号重复": 1,          # R1 出现两次
        "数量不符": 1,          # R1,R2,R3 数量写 2
        "NC不焊件": 2,          # R6、C28/C29
        "缺制造商料号": 3,      # R6、C28/C29、U1、TP1 至少 3
        "空封装": 1,            # R6
        "值与料号不一致(启发式)": 1,  # RN3/RN4 标 100K 料号是 100Ω
    })

    # 用例 3：三板合并采购单（英文表头）
    check_case("三板合并BOM", "bom_merged_3boards.csv", {
        "位号重复": 0,
        "数量不符": 0,
        "同值不同封装": 1,      # 100nF 有 0603 和 0402
        "Type-C多型号": 1,      # 三种 Type-C 座子
        "缺立创料号": 2,        # J1、J3
    })

    print("\n" + "=" * 50)
    if failures:
        print(f"❌ {len(failures)} 项失败：{failures}")
        return 1
    print("✅ 全部测试通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
