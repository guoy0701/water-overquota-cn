#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""非居民用水超定额（超计划）累进加价计算工具。

只用 Python 3.8+ 标准库。预设规则见同目录 rules_cn.json，可用 --rule-file 自定义。
子命令：rules / calc / compare / plan。
"""
import argparse
import csv
import json
import os
import re
import sys
from decimal import Decimal, ROUND_HALF_UP

DEFAULT_RULES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rules_cn.json")
MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")


class ToolError(Exception):
    """输入错误：打印信息后以退出码 2 结束。"""


# ---------------------------------------------------------------- 基础工具

def q2(x):
    """金额保留 2 位小数，四舍五入（ROUND_HALF_UP）。"""
    return Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def dec(x):
    return Decimal(str(x))


def load_json(path):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        raise ToolError("读取 JSON 失败 %s：%s" % (path, e))


def load_rules_preset():
    if not os.path.exists(DEFAULT_RULES_FILE):
        raise ToolError("找不到预设规则文件 %s" % DEFAULT_RULES_FILE)
    data = load_json(DEFAULT_RULES_FILE)
    rules = data.get("rules") if isinstance(data, dict) else data
    if not rules:
        raise ToolError("预设规则文件里没有 rules")
    return rules


def load_extra_rules(path):
    """--rule-file：整文件或单条 rule 对象均可。返回 list。"""
    data = load_json(path)
    if isinstance(data, dict) and "rules" in data:
        rules = data["rules"]
    elif isinstance(data, dict) and "id" in data:
        rules = [data]
    elif isinstance(data, list):
        rules = data
    else:
        raise ToolError("--rule-file 格式不认识：应为含 rules 的文件或单个 rule 对象（%s）" % path)
    for r in rules:
        if not isinstance(r, dict) or "id" not in r or "period" not in r or "tiers" not in r:
            raise ToolError("--rule-file 里有条目缺少 id/period/tiers：%r" % r)
    return rules


def find_rule(rules, rule_id):
    for r in rules:
        if r.get("id") == rule_id:
            return r
    ids = ", ".join(r.get("id", "?") for r in rules)
    raise ToolError("找不到规则 id：%s（可用：%s）" % (rule_id, ids))


# ---------------------------------------------------------------- CSV 与价格

def read_usage_csv(path):
    """读用水 CSV，返回 {year: {month(1-12): Decimal}}。同月重复、数字非法报 ToolError。"""
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
    except OSError as e:
        raise ToolError("读取用水 CSV 失败 %s：%s" % (path, e))
    if not rows:
        raise ToolError("用水 CSV 为空：%s" % path)
    header = [h.strip().lstrip("﻿") for h in rows[0]]
    if header[:2] != ["month", "m3"]:
        raise ToolError("CSV 表头应为 month,m3，实际为 %r" % rows[0])
    by_year = {}
    seen = set()
    for lineno, row in enumerate(rows[1:], start=2):
        if not row or all(not c.strip() for c in row):
            continue
        if len(row) < 2:
            raise ToolError("第 %d 行不足两列：%r" % (lineno, row))
        m = MONTH_RE.match(row[0].strip())
        if not m:
            raise ToolError("第 %d 行月份格式应为 YYYY-MM：%r" % (lineno, row[0]))
        year, month = int(m.group(1)), int(m.group(2))
        if not 1 <= month <= 12:
            raise ToolError("第 %d 行月份越界：%r" % (lineno, row[0]))
        key = (year, month)
        if key in seen:
            raise ToolError("第 %d 行月份重复：%s-%02d" % (lineno, year, month))
        seen.add(key)
        raw = row[1].strip()
        try:
            val = Decimal(raw)
        except Exception:
            raise ToolError("第 %d 行用水量不是数字：%r" % (lineno, raw))
        if val < 0:
            raise ToolError("第 %d 行用水量为负：%s" % (lineno, raw))
        by_year.setdefault(year, {})[month] = val
    return by_year


def resolve_price(args):
    """返回基本水价 Decimal。两种给法互斥，都没给或算出 ≤0 报错。"""
    if args.price is not None and (args.composite is not None or args.sewage is not None
                                   or args.resource_tax is not None):
        raise ToolError("--price 与 --composite/--sewage/--resource-tax 不能同时给")
    if args.price is not None:
        p = dec(args.price)
        if p <= 0:
            raise ToolError("基本水价必须大于 0：%s" % args.price)
        return p
    if args.composite is not None or args.sewage is not None or args.resource_tax is not None:
        if args.composite is None or args.sewage is None or args.resource_tax is None:
            raise ToolError("--composite、--sewage、--resource-tax 三个要同时给")
        base = dec(args.composite) - dec(args.sewage) - dec(args.resource_tax)
        if base <= 0:
            raise ToolError("综合水价 − 污水处理费 − 水资源税 = %s ≤ 0，无法得出基本水价" % base)
        return base
    raise ToolError("必须给价格：--price，或 --composite/--sewage/--resource-tax")


def parse_plan_list(s, n, flag):
    parts = s.split(",")
    if len(parts) != n:
        raise ToolError("%s 应有 %d 个逗号分隔的数：%r" % (flag, n, s))
    out = []
    for p in parts:
        try:
            out.append(Decimal(p.strip()))
        except Exception:
            raise ToolError("%s 里有非数字：%r" % (flag, s))
    return out


# ---------------------------------------------------------------- 核心计算

def get_tiers(rule, category):
    """返回 (档位列表 [(upper|None, multiplier)] 或 None, 是否代算)。
    值为 'general' 表示继承 general；null/缺失表示该类别不代算。"""
    tiers = rule["tiers"]
    spec = tiers.get(category, None)
    if spec is None:
        return None, False
    if isinstance(spec, str):
        ref = spec.strip()
        if ref != "general":
            raise ToolError("规则 %s：类别 %s 的引用 %r 不认识（只支持 'general'）" %
                            (rule.get("id"), category, ref))
        spec = tiers.get("general")
        if not isinstance(spec, list):
            raise ToolError("规则 %s：类别 %s 引用 general 但 general 不是列表" %
                            (rule.get("id"), category))
    if not isinstance(spec, list) or not spec:
        return None, False
    out = []
    prev = None
    for item in spec:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ToolError("规则 %s：档位 %r 应为 [上限比例, 倍数]" % (rule.get("id"), item))
        upper = item[0]
        if upper is not None:
            upper = float(upper)
            if prev is not None and upper <= prev:
                raise ToolError("规则 %s：档位上限未递增：%r" % (rule.get("id"), spec))
            prev = upper
        out.append((upper, dec(item[1])))
    if out[-1][0] is not None:
        raise ToolError("规则 %s：最后一档上限应为 null" % rule.get("id"))
    return out, True


def tier_surcharge(tiers, excess, quota, price, ratio_denom):
    """分段计算加收（按水量分段，不是整段适用）。
    全部参数为 Decimal；excess ≥ 0；quota 用于把比例换算成水量；ratio_denom 是比例分母
    （考核量或结转后可用量）。返回 (total Decimal, detail 列表)。"""
    total = Decimal(0)
    detail = []
    remaining = excess
    prev_cap = Decimal(0)
    for upper, mult in tiers:
        if upper is None:
            cap = remaining + prev_cap  # 以上全部
        else:
            cap = dec(upper) * quota
        vol = cap - prev_cap
        if vol < 0:
            vol = Decimal(0)
        vol = min(vol, remaining)
        amount = q2(vol * price * mult)
        detail.append({
            "upper": upper,
            "multiplier": float(mult),
            "volume": float(q2(vol)),
            "amount": float(amount),
        })
        total += amount
        prev_cap = cap
        if upper is not None:
            remaining -= vol
            if remaining < 0:
                remaining = Decimal(0)
            if remaining == 0:
                break
        else:
            break
    return total, detail


def make_empty_result(rule, category):
    return {"rule": rule.get("id"), "name": rule.get("name"), "category": category,
            "computed": False, "periods": [], "total": Decimal(0),
            "warnings": [], "notes": rule.get("notes", []), "url": rule.get("url")}


def run_calc(rule, usage_by_year, category, plan_args, price, tier_base="available"):
    """按规则周期计算加收。plan_args 键：plan / quarter_plan / month_plan（字符串或 None）。
    返回 result dict，periods 每项：
      {period, use, quota, excess, tiers:[{upper, multiplier, volume, amount}], surcharge}
    """
    tiers, computed = get_tiers(rule, category)
    result = make_empty_result(rule, category)
    if not computed:
        return result
    result["computed"] = True

    annual_plan = dec(plan_args["plan"]) if plan_args.get("plan") else None
    period = rule.get("period")
    years = sorted(usage_by_year.keys())

    def add_period(label, U, P, denom, carryover=None):
        E = max(Decimal(0), U - P)
        t, detail = tier_surcharge(tiers, E, P, price, dec(denom))
        entry = {"period": label, "use": float(U), "quota": float(P), "excess": float(E),
                 "tiers": detail, "surcharge": float(q2(t))}
        result["periods"].append(entry)
        return t

    if period == "year":
        if annual_plan is None:
            raise ToolError("按年考核的规则需要 --plan 年度计划")
        for year in years:
            months = usage_by_year[year]
            n = len(months)
            if n == 0:
                result["warnings"].append("%d 年没有任何月份数据" % year)
                continue
            total_use = sum(months.values(), Decimal(0))
            P = annual_plan
            label = "%d年" % year
            if n < 12:
                P = q2(annual_plan * dec(n) / dec(12))
                label = "%d年(%d个月)" % (year, n)
                result["warnings"].append("%d 年只有 %d 个月数据，按比例折算计划（考核量 %s m³）" %
                                          (year, n, P))
            result["total"] += add_period(label, total_use, P, P)
    elif period == "quarter":
        if plan_args.get("quarter_plan"):
            q_plans = parse_plan_list(plan_args["quarter_plan"], 4, "--quarter-plan")
        elif annual_plan is not None:
            q_plans = [annual_plan / 4] * 4
        else:
            raise ToolError("按季考核的规则需要 --plan 年度计划或 --quarter-plan")
        for year in years:
            months = usage_by_year[year]
            carryover = Decimal(0)
            for qi in range(4):
                ms = list(range(qi * 3 + 1, qi * 3 + 4))
                present = [m for m in ms if m in months]
                if not present:
                    result["warnings"].append("%d 年第 %d 季度没有月份数据" % (year, qi + 1))
                U = sum((months.get(m, Decimal(0)) for m in ms), Decimal(0))
                P_q = q_plans[qi]
                if rule.get("carry") == "surplus_forward":
                    carry_in = carryover
                    A = P_q + carryover
                    if U <= A:
                        E = Decimal(0)
                        carryover = A - U
                    else:
                        E = U - A
                        carryover = Decimal(0)
                    denom = P_q if tier_base == "plan" else A
                    t, detail = tier_surcharge(tiers, E, A, price, dec(denom))
                    result["periods"].append({
                        "period": "Q%d" % (qi + 1),
                        "use": float(U), "quota": float(P_q), "excess": float(E),
                        "tiers": detail, "surcharge": float(q2(t)),
                        "carryover_in": float(carry_in), "available": float(A),
                    })
                    result["total"] += t
                else:
                    result["total"] += add_period("Q%d" % (qi + 1), U, P_q, P_q)
                    carryover = Decimal(0)
    elif period == "month":
        if plan_args.get("month_plan"):
            m_plans = parse_plan_list(plan_args["month_plan"], 12, "--month-plan")
        elif annual_plan is not None:
            m_plans = [annual_plan / 12] * 12
        else:
            raise ToolError("按月考核的规则需要 --plan 年度计划或 --month-plan")
        for year in years:
            months = usage_by_year[year]
            for mi in range(1, 13):
                if mi not in months:
                    result["warnings"].append("%d 年 %d 月没有数据" % (year, mi))
                U = months.get(mi, Decimal(0))
                result["total"] += add_period("%d年%02d月" % (year, mi), U, m_plans[mi - 1],
                                              m_plans[mi - 1])
    else:
        raise ToolError("规则 %s 的 period %r 不认识" % (rule.get("id"), period))

    result["total"] = q2(result["total"])
    return result


# ---------------------------------------------------------------- 输出

def fmt_money(x):
    return "%.2f" % x


def print_rules(rules):
    print("%-14s %-16s %-8s %-6s %-22s %s" % ("id", "名称", "周期", "结转", "生效日", "文号"))
    for r in rules:
        print("%-14s %-16s %-8s %-6s %-22s %s" % (
            r.get("id", "?"), r.get("name", "?"), r.get("period", "?"),
            "结转" if r.get("carry") == "surplus_forward" else "不结转",
            r.get("effective", "?"), r.get("doc", "?")))
        print("               verified: %s" % r.get("verified", "?"))


def print_calc(result, price):
    if not result["computed"]:
        print("规则 %s（%s）对类别 %s 不代算（原文口径不清或不加价），surcharge 记为 null。" %
              (result["rule"], result.get("name", ""), result["category"]))
        print("notes：")
        for n in result["notes"]:
            print("  - %s" % n)
        print("来源：%s" % result.get("url", ""))
        return
    print("规则：%s（%s）  类别：%s  基本水价：%s 元/m³" %
          (result["rule"], result.get("name", ""), result["category"], fmt_money(price)))
    for w in result["warnings"]:
        print("[警告] %s" % w)
    for p in result["periods"]:
        print("%s：用水 %.2f，考核量 %.2f，超出 %.2f" %
              (p["period"], p["use"], p["quota"], p["excess"]))
        if "available" in p:
            print("    期初结转 %.2f，本季可用 %.2f" % (p["carryover_in"], p["available"]))
        for t in p["tiers"]:
            up = ("%g%%" % (t["upper"] * 100)) if t["upper"] is not None else "以上"
            print("    %s档：倍数 ×%g，水量 %.2f，加收 %.2f 元" %
                  (up, t["multiplier"], t["volume"], t["amount"]))
        print("    加收：%s 元" % fmt_money(p["surcharge"] or 0))
    print("合计加收：%s 元" % fmt_money(result["total"]))
    print("notes：")
    for n in result["notes"]:
        print("  - %s" % n)
    print("来源：%s" % result.get("url", ""))


def calc_to_json(result, price):
    return {
        "rule": result["rule"],
        "category": result["category"],
        "base_price": float(price),
        "periods": [{
            "period": p["period"], "use": p["use"], "quota": p["quota"], "excess": p["excess"],
            "tiers": p.get("tiers") if result["computed"] else None,
            "surcharge": p.get("surcharge") if result["computed"] else None,
        } for p in result["periods"]],
        "total_surcharge": float(result["total"]) if result["computed"] else None,
        "warnings": result["warnings"],
        "notes": result["notes"],
        "url": result.get("url"),
    }


# ---------------------------------------------------------------- 子命令

def cmd_rules(args):
    rules = load_rules_preset()
    if getattr(args, "rule_file", None):
        rules = rules + load_extra_rules(args.rule_file)
    print_rules(rules)
    return 0


def collect_single_rule(args):
    """calc 用：返回恰好一条规则。"""
    rules = load_rules_preset()
    if args.rule and args.rule_file:
        raise ToolError("--rule 与 --rule-file 只能二选一")
    if args.rule:
        rules = [find_rule(rules, args.rule)]
    elif args.rule_file:
        rules = load_extra_rules(args.rule_file)
    if len(rules) != 1:
        raise ToolError("calc 需要恰好一条规则，请用 --rule <id> 或 --rule-file 指定")
    return rules[0]


def cmd_calc(args):
    price = resolve_price(args)
    usage = read_usage_csv(args.usage)
    plan_args = {"plan": args.plan, "quarter_plan": args.quarter_plan, "month_plan": args.month_plan}
    rule = collect_single_rule(args)
    result = run_calc(rule, usage, args.category, plan_args, price)
    if args.as_json:
        print(json.dumps(calc_to_json(result, price), ensure_ascii=False, indent=2))
    else:
        print_calc(result, price)
    return 0


def cmd_compare(args):
    price = resolve_price(args)
    usage = read_usage_csv(args.usage)
    plan_args = {"plan": args.plan, "quarter_plan": args.quarter_plan, "month_plan": args.month_plan}
    rules = load_rules_preset()
    if args.rule_file:
        rules = rules + load_extra_rules(args.rule_file)
    results = []
    for rule in rules:
        try:
            res = run_calc(rule, usage, args.category, plan_args, price)
        except ToolError as e:
            res = make_empty_result(rule, args.category)
            res["warnings"] = ["计算失败：%s" % e]
        results.append(res)
    computed = sorted([r for r in results if r["computed"]],
                      key=lambda r: (-r["total"], r["rule"]))
    not_computed = [r for r in results if not r["computed"]]
    ordered = computed + not_computed

    if args.as_json:
        print(json.dumps([calc_to_json(r, price) for r in ordered],
                         ensure_ascii=False, indent=2))
        return 0

    print("对比：类别 %s，基本水价 %s 元/m³（按加收从高到低，不代算的排最后）" %
          (args.category, fmt_money(price)))
    for r in ordered:
        if r["computed"]:
            note = ("；".join(r["warnings"])) if r["warnings"] else ""
            print("%-14s %-16s %12s 元%s" % (r["rule"], r.get("name", ""),
                                             fmt_money(r["total"]),
                                             ("（%s）" % note) if note else ""))
        else:
            print("%-14s %-16s %12s   不代算（notes 见 --rule %s --json 输出）" %
                  (r["rule"], r.get("name", ""), "-", r["rule"]))
    return 0


def split_quota(total, weights):
    """按权重把总量拆成整数份：四舍五入，差额补到最后一份，保证之和 = round(total)。"""
    total_int = int(dec(total).to_integral_value(rounding=ROUND_HALF_UP))
    wsum = sum(weights, Decimal(0))
    n = len(weights)
    if wsum <= 0:
        base = total_int // n
        parts = [base] * n
        parts[-1] = total_int - base * (n - 1)
        return parts
    parts = []
    acc = 0
    for i, w in enumerate(weights):
        if i == n - 1:
            parts.append(total_int - acc)
        else:
            share = int(q2(dec(total_int) * w / wsum).to_integral_value(rounding=ROUND_HALF_UP))
            parts.append(share)
            acc += share
    return parts


def cmd_plan(args):
    price = resolve_price(args)
    usage = read_usage_csv(args.usage)
    annual_plan = dec(args.annual_plan)
    rule = find_rule(load_rules_preset(), args.rule)
    period = rule.get("period")

    years = sorted(usage.keys())
    if not years:
        raise ToolError("用水 CSV 里没有数据")
    year = years[-1]
    months = usage[year]
    if len(months) != 12:
        raise ToolError("plan 需要完整 12 个月的去年数据，%d 年只有 %d 个月" % (year, len(months)))

    if period == "year":
        msg = "%s 按年考核，季度怎么拆不影响加价：加收只由全年用水总量和年度计划决定。" % rule.get("name")
        if args.as_json:
            print(json.dumps({"rule": rule.get("id"), "name": rule.get("name"),
                              "conclusion": msg}, ensure_ascii=False, indent=2))
        else:
            print(msg)
        return 0

    if period == "quarter":
        group_sizes = [3, 3, 3, 3]
        labels = ["第一季度", "第二季度", "第三季度", "第四季度"]
    elif period == "month":
        group_sizes = [1] * 12
        labels = ["%d月" % m for m in range(1, 13)]
    else:
        raise ToolError("规则 %s 的 period %r 不认识" % (rule.get("id"), period))

    groups = []
    idx = 0
    for size in group_sizes:
        groups.append(sum((months.get(m, Decimal(0)) for m in range(idx + 1, idx + 1 + size)),
                          Decimal(0)))
        idx += size

    even_plan = [annual_plan / len(groups)] * len(groups)
    curve_plan = split_quota(annual_plan, groups)

    def run_with(plans):
        pa = {"plan": None,
              "quarter_plan": ",".join(str(p) for p in plans) if period == "quarter" else None,
              "month_plan": ",".join(str(p) for p in plans) if period == "month" else None}
        return run_calc(rule, usage, args.category, pa, price, tier_base=args.tier_base)

    res_even = run_with(even_plan)
    res_curve = run_with(curve_plan)
    if not res_even["computed"] or not res_curve["computed"]:
        raise ToolError("规则 %s 对类别 %s 不代算，无法给拆分建议" % (rule.get("id"), args.category))

    saving = q2(res_even["total"] - res_curve["total"])
    if saving < 0:
        saving = Decimal("0.00")
    conclusion = "按用水曲线申报可少交 %s 元" % fmt_money(saving)

    if args.as_json:
        out = {
            "rule": rule.get("id"), "name": rule.get("name"), "category": args.category,
            "usage_year": year, "annual_plan": float(annual_plan), "base_price": float(price),
            "even_split": {"plan": [float(q2(p)) for p in even_plan],
                           "surcharge": float(res_even["total"]),
                           "result": calc_to_json(res_even, price)},
            "curve_split": {"plan": curve_plan,
                            "surcharge": float(res_curve["total"]),
                            "result": calc_to_json(res_curve, price)},
            "saving": float(saving),
            "conclusion": conclusion,
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    base_note = ""
    if rule.get("carry") == "surplus_forward":
        base_note = "，分档分母 %s" % ("本季计划" if args.tier_base == "plan" else "本季可用量（含结转）")
    print("%s（%d 年实际用水，基本水价 %s 元/m³，类别 %s%s）" %
          (rule.get("name"), year, fmt_money(price), args.category, base_note))
    print("明年年度计划：%s m³" % fmt_money(annual_plan))
    for name, plans, res in (("均分方案", even_plan, res_even), ("按用水曲线方案", curve_plan, res_curve)):
        print("\n【%s】" % name)
        for lab, p, per in zip(labels, plans, res["periods"]):
            extra = ""
            if "available" in per:
                extra = "（本季可用 %.2f）" % per["available"]
            print("  %-6s 计划 %12.2f  用水 %12.2f  超出 %12.2f%s  加收 %10s 元" %
                  (lab, float(q2(p)), per["use"], per["excess"], extra,
                   fmt_money(per["surcharge"] or 0)))
        print("  加收合计：%s 元（各期计划之和 %s = 年度计划）" %
              (fmt_money(res["total"]), fmt_money(sum((dec(p) for p in plans), Decimal(0)))))
    print("\n结论：%s" % conclusion)
    return 0


# ---------------------------------------------------------------- main

def build_parser():
    ap = argparse.ArgumentParser(prog="water_overquota_cn.py",
                                 description="非居民用水超定额累进加价计算工具")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add_common(sp, need_plan):
        sp.add_argument("--usage", required=True, help="用水 CSV（表头 month,m3）")
        if need_plan:
            sp.add_argument("--plan", type=str, default=None, help="年度计划 m³")
            sp.add_argument("--quarter-plan", type=str, default=None, help="四个季度计划，逗号分隔")
            sp.add_argument("--month-plan", type=str, default=None, help="12 个月计划，逗号分隔")
        sp.add_argument("--price", type=str, default=None, help="基本水价 元/m³")
        sp.add_argument("--composite", type=str, default=None, help="综合水价 元/m³")
        sp.add_argument("--sewage", type=str, default=None, help="污水处理费 元/m³")
        sp.add_argument("--resource-tax", type=str, default=None, help="水资源税 元/m³")
        sp.add_argument("--category", choices=["general", "high", "special"], default="general")
        sp.add_argument("--rule", type=str, default=None, help="预设规则 id")
        sp.add_argument("--rule-file", type=str, default=None, help="自定义规则 JSON")
        sp.add_argument("--json", action="store_true", dest="as_json")

    sub.add_parser("rules", help="列出预设规则").add_argument(
        "--rule-file", type=str, default=None, help=argparse.SUPPRESS)
    add_common(sub.add_parser("calc", help="按单一规则计算加收"), need_plan=True)
    add_common(sub.add_parser("compare", help="所有预设规则对比"), need_plan=True)

    pl = sub.add_parser("plan", help="季度/月度拆分方案对比")
    pl.add_argument("--usage", required=True)
    pl.add_argument("--annual-plan", type=str, required=True, help="明年预计年度总量 m³")
    pl.add_argument("--price", type=str, default=None)
    pl.add_argument("--composite", type=str, default=None)
    pl.add_argument("--sewage", type=str, default=None)
    pl.add_argument("--resource-tax", type=str, default=None)
    pl.add_argument("--category", choices=["general", "high", "special"], default="general")
    pl.add_argument("--rule", required=True, help="预设规则 id（必填）")
    pl.add_argument("--tier-base", choices=["available", "plan"], default="available",
                    help="结转规则分母：available=可用量（默认），plan=本季度计划")
    pl.add_argument("--json", action="store_true", dest="as_json")
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        if args.cmd == "rules":
            return cmd_rules(args)
        if args.cmd == "calc":
            return cmd_calc(args)
        if args.cmd == "compare":
            return cmd_compare(args)
        if args.cmd == "plan":
            return cmd_plan(args)
    except ToolError as e:
        print("错误：%s" % e, file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())