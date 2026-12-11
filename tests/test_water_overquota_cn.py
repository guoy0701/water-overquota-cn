# -*- coding: utf-8 -*-
"""water_overquota_cn.py 的单元测试。运行：python -m unittest discover -s tests -v"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import water_overquota_cn as w  # noqa: E402

EXAMPLE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "examples", "factory_2025.csv")

FACTORY_USAGE = {
    "use": [6000, 5800, 6200, 7000, 8500, 10000, 11500, 11800, 10200, 8000, 6500, 6000],
}


def factory_usage():
    by_year = {}
    for i, v in enumerate(FACTORY_USAGE["use"], start=1):
        by_year.setdefault(2025, {})[i] = Decimal(v)
    return by_year


def preset(rule_id):
    for r in w.load_rules_preset():
        if r["id"] == rule_id:
            return r
    raise KeyError(rule_id)


def calc_result(rule_id, usage=None, category="general", plan=None, quarter_plan=None,
                month_plan=None, price=Decimal(3), tier_base="available"):
    rule = preset(rule_id) if isinstance(rule_id, str) else rule_id
    pa = {"plan": plan, "quarter_plan": quarter_plan, "month_plan": month_plan}
    return w.run_calc(rule, usage if usage is not None else factory_usage(),
                      category, pa, price, tier_base=tier_base)


class Args:
    """构造带默认值的参数对象。"""
    def __init__(self, **kw):
        self.usage = EXAMPLE
        self.plan = None
        self.quarter_plan = None
        self.month_plan = None
        self.price = None
        self.composite = None
        self.sewage = None
        self.resource_tax = None
        self.category = "general"
        self.rule = None
        self.rule_file = None
        self.annual_plan = None
        self.tier_base = "available"
        self.as_json = False
        for k, v in kw.items():
            setattr(self, k, v)


def run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = w.main(argv)
    return rc, out.getvalue(), err.getvalue()


def write_temp_csv(content):
    fd, path = tempfile.mkstemp(suffix=".csv", text=True)
    with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as f:
        f.write(content)
    return path


def write_temp_json(obj):
    fd, path = tempfile.mkstemp(suffix=".json", text=True)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    return path


# ---------------------------------------------------------------- tier_surcharge

class TestTierSurcharge(unittest.TestCase):
    def test_shanghai_example_750(self):
        # P=1000、E=350、价 3，[[0.2,0.5],[0.5,1.0],[null,2.0]] → 750.00
        tiers, _ = w.get_tiers({"id": "t", "tiers": {"general": [[0.2, 0.5], [0.5, 1.0], [None, 2.0]]}},
                               "general")
        total, detail = w.tier_surcharge(tiers, Decimal(350), Decimal(1000), Decimal(3), Decimal(1000))
        self.assertEqual(total, Decimal("750.00"))
        self.assertEqual([d["amount"] for d in detail[:2]], [300.0, 450.0])

    def test_baotou_high_four_tiers_1100(self):
        # P=1000、E=450、价 2，四档 → 1100.00
        tiers, _ = w.get_tiers({"id": "t", "tiers": {"general": [[0.2, 0.5], [0.3, 1.0],
                                                                 [0.4, 2.0], [None, 3.0]]}}, "general")
        total, _detail = w.tier_surcharge(tiers, Decimal(450), Decimal(1000), Decimal(2), Decimal(1000))
        self.assertEqual(total, Decimal("1100.00"))

    def test_no_excess_zero(self):
        tiers, _ = w.get_tiers({"id": "t", "tiers": {"general": [[0.2, 0.5], [None, 2.0]]}}, "general")
        total, detail = w.tier_surcharge(tiers, Decimal(0), Decimal(1000), Decimal(3), Decimal(1000))
        self.assertEqual(total, Decimal(0))
        self.assertTrue(all(d["amount"] == 0 for d in detail))


# ---------------------------------------------------------------- calc 各地

class TestCalcRules(unittest.TestCase):
    def test_weihai_year_no_excess(self):
        # 示例工厂合计 97500，年度计划 100000 → 加收 0
        res = calc_result("weihai", plan="100000")
        self.assertTrue(res["computed"])
        self.assertEqual(res["total"], Decimal("0.00"))
        self.assertEqual(res["periods"][0]["excess"], 0.0)

    def test_weihai_year_excess_22500(self):
        # 年度计划 100000 → 加收 0；计划 90000 → E=7500，10% 档上限 9000 > 7500 → 7500×3×1 = 22500.00
        res0 = calc_result("weihai", plan="100000")
        self.assertEqual(res0["periods"][0]["excess"], 0.0)
        self.assertEqual(res0["total"], Decimal("0.00"))
        res = calc_result("weihai", plan="90000")
        p = res["periods"][0]
        self.assertEqual(p["excess"], 7500.0)
        self.assertEqual(p["surcharge"], 22500.00)
        self.assertEqual(res["total"], Decimal("22500.00"))

    def test_shanghai_quarter_carry_none_18750(self):
        # Q3 用水 33500 超 8500（34%）→ 18000.00；Q2 超 500 → 750.00；合计 18750.00
        res = calc_result("shanghai", plan="100000")
        q = {p["period"]: p for p in res["periods"]}
        self.assertEqual(q["Q3"]["excess"], 8500.0)
        self.assertEqual(q["Q3"]["surcharge"], 18000.00)
        self.assertEqual(q["Q2"]["surcharge"], 750.00)
        self.assertEqual(q["Q1"]["surcharge"], 0.0)
        self.assertEqual(q["Q4"]["surcharge"], 0.0)
        self.assertEqual(res["total"], Decimal("18750.00"))

    def test_shijiazhuang_carry_forward_9000(self):
        # Q1 结转 7000；Q2 可用 32000 结转 6500；Q3 可用 31500 超 2000（<0.2）→ 9000.00
        res = calc_result("shijiazhuang", plan="100000")
        q = {p["period"]: p for p in res["periods"]}
        self.assertEqual(q["Q1"]["carryover_in"], 0.0)
        self.assertEqual(q["Q1"]["available"], 25000.0)
        self.assertEqual(q["Q2"]["carryover_in"], 7000.0)
        self.assertEqual(q["Q2"]["available"], 32000.0)
        self.assertEqual(q["Q3"]["carryover_in"], 6500.0)
        self.assertEqual(q["Q3"]["available"], 31500.0)
        self.assertEqual(q["Q3"]["excess"], 2000.0)
        self.assertEqual(q["Q3"]["surcharge"], 9000.00)  # 2000×3×1.5
        self.assertEqual(q["Q4"]["excess"], 0.0)
        self.assertEqual(res["total"], Decimal("9000.00"))

    def test_shijiazhuang_tier_base_plan_same(self):
        # --tier-base plan 时比例 2000/25000 仍在第一档，同为 9000.00
        res = calc_result("shijiazhuang", plan="100000", tier_base="plan")
        q3 = [p for p in res["periods"] if p["period"] == "Q3"][0]
        self.assertEqual(q3["surcharge"], 9000.00)
        self.assertEqual(res["total"], Decimal("9000.00"))

    def test_shijiazhuang_special_not_computed(self):
        # 石家庄 special → 不代算，surcharge null
        res = calc_result("shijiazhuang", category="special", plan="100000")
        self.assertFalse(res["computed"])
        js = w.calc_to_json(res, Decimal(3))
        self.assertIsNone(js["total_surcharge"])
        self.assertTrue(all(p["surcharge"] is None and p["tiers"] is None for p in js["periods"]))

    def test_shanghai_high_inherits_general(self):
        a = calc_result("shanghai", plan="100000", category="general")
        b = calc_result("shanghai", plan="100000", category="high")
        self.assertEqual(a["total"], b["total"])

    def test_partial_year_scaling_with_warning(self):
        # 只有 6 个月：按年折算计划并有警告
        usage = {2025: {i: Decimal(6000) for i in range(1, 7)}}  # 合计 36000
        res = w.run_calc(preset("weihai"), usage, "general",
                         {"plan": "100000", "quarter_plan": None, "month_plan": None}, Decimal(3))
        p = res["periods"][0]
        self.assertEqual(p["quota"], 50000.0)  # 100000 × 6/12
        self.assertEqual(p["excess"], 0.0)
        self.assertTrue(any("折算" in wmsg for wmsg in res["warnings"]))

    def test_multi_year_split(self):
        # 数据跨年：各年分别处理
        usage = {2024: {1: Decimal(50000)}, 2025: factory_usage()[2025]}
        res = w.run_calc(preset("weihai"), usage, "general",
                         {"plan": "100000", "quarter_plan": None, "month_plan": None}, Decimal(3))
        labels = [p["period"] for p in res["periods"]]
        self.assertTrue(any(l.startswith("2024年") for l in labels))
        self.assertIn("2025年", labels)


# ---------------------------------------------------------------- 价格与输入错误

class TestPriceAndErrors(unittest.TestCase):
    def test_price_from_composite(self):
        args = Args(price=None, composite="5.5", sewage="1.4", resource_tax="0.6")
        self.assertEqual(w.resolve_price(args), Decimal("3.5"))

    def test_price_non_positive_errors(self):
        args = Args(price=None, composite="3.0", sewage="2.0", resource_tax="1.0")
        with self.assertRaises(w.ToolError):
            w.resolve_price(args)

    def test_no_price_errors(self):
        with self.assertRaises(w.ToolError):
            w.resolve_price(Args())

    def test_duplicate_month_rc2(self):
        path = write_temp_csv("month,m3\n2025-01,100\n2025-01,200\n")
        try:
            rc, out, err = run_main(["calc", "--rule", "weihai", "--usage", path,
                                     "--plan", "1000", "--price", "3"])
            self.assertEqual(rc, 2)
            self.assertIn("重复", err)
        finally:
            os.unlink(path)

    def test_bad_number_rc2(self):
        path = write_temp_csv("month,m3\n2025-01,abc\n")
        try:
            rc, out, err = run_main(["calc", "--rule", "weihai", "--usage", path,
                                     "--plan", "1000", "--price", "3"])
            self.assertEqual(rc, 2)
        finally:
            os.unlink(path)

    def test_missing_price_rc2(self):
        rc, out, err = run_main(["calc", "--rule", "weihai", "--usage", EXAMPLE, "--plan", "1000"])
        self.assertEqual(rc, 2)

    def test_rule_file_single_rule_object(self):
        rule = {"id": "mycity", "name": "测试市", "doc": "测发改〔2026〕1号", "url": "http://x",
                "effective": "2026-01-01", "period": "year", "carry": "none", "verified": "原文",
                "tiers": {"general": [[0.2, 1.0], [None, 2.0]], "high": "general", "special": None},
                "notes": ["测试"]}
        path = write_temp_json(rule)
        try:
            rc, out, err = run_main(["calc", "--rule-file", path, "--usage", EXAMPLE,
                                     "--plan", "90000", "--price", "3"])
            self.assertEqual(rc, 0, err)
            # E=7500：7500×3×1 = 22500 全在第一档（20%×90000=18000 ≥ 7500）
            self.assertIn("22500.00", out)
        finally:
            os.unlink(path)

    def test_bom_utf8_csv_ok(self):
        path = write_temp_csv("month,m3\n2025-01,100\n")  # utf-8-sig 写入即带 BOM
        try:
            data = w.read_usage_csv(path)
            self.assertEqual(data[2025][1], Decimal(100))
        finally:
            os.unlink(path)


# ---------------------------------------------------------------- plan / compare / rules / json

class TestPlanCompareRules(unittest.TestCase):
    def test_plan_shanghai_even_vs_curve(self):
        rc, out, err = run_main(["plan", "--rule", "shanghai", "--usage", EXAMPLE,
                                 "--annual-plan", "100000", "--price", "3"])
        self.assertEqual(rc, 0, err)
        self.assertIn("18750.00", out)  # 均分方案加收
        self.assertIn("结论：按用水曲线申报可少交", out)
        # 曲线方案四季之和 = 100000，且加收 < 18750
        m = run_main(["plan", "--rule", "shanghai", "--usage", EXAMPLE,
                      "--annual-plan", "100000", "--price", "3", "--json"])
        js = json.loads(m[1])
        self.assertEqual(sum(js["curve_split"]["plan"]), 100000)
        self.assertLess(js["curve_split"]["surcharge"], 18750.0)
        self.assertLessEqual(js["saving"], 18750.0)

    def test_plan_weihai_year_conclusion(self):
        rc, out, err = run_main(["plan", "--rule", "weihai", "--usage", EXAMPLE,
                                 "--annual-plan", "100000", "--price", "3"])
        self.assertEqual(rc, 0, err)
        self.assertIn("按年考核", out)

    def test_plan_incomplete_year_rc2(self):
        path = write_temp_csv("month,m3\n2025-01,100\n2025-02,200\n")
        try:
            rc, out, err = run_main(["plan", "--rule", "shanghai", "--usage", path,
                                     "--annual-plan", "100000", "--price", "3"])
            self.assertEqual(rc, 2)
        finally:
            os.unlink(path)

    def test_compare_sorted_and_tail(self):
        rc, out, err = run_main(["compare", "--usage", EXAMPLE, "--plan", "100000",
                                 "--price", "3", "--json"])
        self.assertEqual(rc, 0, err)
        rows = json.loads(out)
        # 预设 9 条 + 无额外；不代算的（special=null 的两条）排最后
        self.assertGreaterEqual(len(rows), 9)
        computed = [r for r in rows if r["total_surcharge"] is not None]
        not_computed = [r for r in rows if r["total_surcharge"] is None]
        self.assertGreaterEqual(len(computed), 7)
        totals = [r["total_surcharge"] for r in computed]
        self.assertEqual(totals, sorted(totals, reverse=True))
        # 不代算的必须全部排在 computed 之后
        idx_nc = [rows.index(r) for r in not_computed]
        idx_c = [rows.index(r) for r in computed]
        self.assertTrue(all(i > max(idx_c) for i in idx_nc))

    def test_compare_plus_rule_file(self):
        rule = {"id": "mycity2", "name": "测试市2", "doc": "x", "url": "http://x",
                "effective": "2026-01-01", "period": "year", "carry": "none", "verified": "原文",
                "tiers": {"general": [[0.1, 2.0], [None, 4.0]], "high": "general", "special": "general"},
                "notes": []}
        path = write_temp_json(rule)
        try:
            rc, out, err = run_main(["compare", "--usage", EXAMPLE, "--plan", "90000",
                                     "--price", "3", "--json", "--rule-file", path])
            self.assertEqual(rc, 0, err)
            rows = json.loads(out)
            self.assertEqual(len(rows), 10)
            ids = [r["rule"] for r in rows]
            self.assertIn("mycity2", ids)
        finally:
            os.unlink(path)

    def test_rules_lists_all(self):
        rc, out, err = run_main(["rules"])
        self.assertEqual(rc, 0, err)
        for rid in ["shanghai", "shijiazhuang", "weihai", "rongcheng", "zibo",
                    "heyuan", "wujiaqu", "baotou", "beijing"]:
            self.assertIn(rid, out)

    def test_calc_json_shape(self):
        rc, out, err = run_main(["calc", "--rule", "shanghai", "--usage", EXAMPLE,
                                 "--plan", "100000", "--price", "3", "--json"])
        self.assertEqual(rc, 0, err)
        js = json.loads(out)
        self.assertEqual(js["rule"], "shanghai")
        self.assertEqual(js["category"], "general")
        self.assertEqual(js["base_price"], 3.0)
        self.assertEqual(len(js["periods"]), 4)
        self.assertEqual(js["total_surcharge"], 18750.0)
        keys = set(js.keys())
        self.assertTrue({"rule", "category", "base_price", "periods", "total_surcharge",
                         "warnings", "notes", "url"} <= keys)
        for p in js["periods"]:
            self.assertTrue({"period", "use", "quota", "excess", "tiers", "surcharge"}
                            <= set(p.keys()))

    def test_split_quota_sums(self):
        parts = w.split_quota(Decimal(100000), [Decimal(17200), Decimal(25500),
                                                Decimal(33500), Decimal(20500)])
        self.assertEqual(sum(parts), 100000)
        self.assertEqual(len(parts), 4)

    def test_month_period_custom_rule(self):
        rule = {"id": "monthly", "name": "月考核市", "doc": "x", "url": "http://x",
                "effective": "2026-01-01", "period": "month", "carry": "none", "verified": "原文",
                "tiers": {"general": [[0.2, 0.5], [None, 2.0]], "high": "general", "special": "general"},
                "notes": []}
        usage = {2025: {**{1: Decimal(10000)}, **{i: Decimal(5000) for i in range(2, 13)}}}
        res = w.run_calc(rule, usage, "general",
                         {"plan": "60000", "quarter_plan": None, "month_plan": None}, Decimal(3))
        # 月度计划 5000；1 月 10000 超 5000：第一档 20%×5000=1000 水量 ×3×0.5，
        # 其余 4000 ×3×2 → 1500 + 24000 = 25500.00
        jan = res["periods"][0]
        self.assertEqual(jan["excess"], 5000.0)
        self.assertEqual(jan["surcharge"], 25500.00)
        self.assertEqual(res["total"], Decimal("25500.00"))


if __name__ == "__main__":
    unittest.main()