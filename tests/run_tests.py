"""端到端核对脚本：服务层断言 + Flask HTTP 冒烟。

运行：python3 tests/run_tests.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from fractions import Fraction

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app import services  # noqa: E402
from app.db import get_db  # noqa: E402
from app.sample import seed_sample  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, got, want):
    global PASS, FAIL
    if got == want:
        PASS += 1
        print(f"  ✓ {name}: {got}")
    else:
        FAIL += 1
        print(f"  ✗ {name}: got={got!r}, want={want!r}")


def expect_error(name: str, fn, needle: str = ""):
    global PASS, FAIL
    try:
        fn()
    except services.ServiceError as exc:
        if needle and needle not in str(exc):
            FAIL += 1
            print(f"  ✗ {name}: 报错但不含 {needle!r}，实际：{exc}")
        else:
            PASS += 1
            print(f"  ✓ {name}: 正确拒绝（{exc}）")
        return
    FAIL += 1
    print(f"  ✗ {name}: 未拒绝")


def fresh_app():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    app = create_app(database=tmp.name)
    return app, tmp.name


def main() -> int:
    global PASS
    app, db_path = fresh_app()
    with app.app_context():
        db = get_db()
        seed_sample(db)

        print("== 1. 合成样例初始状态 ==")
        state = services.get_state(db)
        check("样例 NAV = 300-100-50 = 150", state["nav"], 150)
        check("样例总份额 300", state["total_shares"], Fraction(300))
        nps = services.nav_per_share(state)
        check("每份净值 1/2", nps, Fraction(1, 2))
        for acc_id, expected in [(1, 34), (2, 33), (3, 33)]:
            info = services.entitlement(db, "L-1001", acc_id)
            check(f"L-1001 户{acc_id} 首次应领 floor(20/3)=6 扣已领0",
                  info["claimable"], 6)
            check(f"L-1001 户{acc_id} 原损失", info["loss"], expected)

        print("== 2. 分次回款之间做申赎（题目指定场景） ==")
        # 回款之间：新户按当前净值 1/2 申购 100 -> 份额 200
        msg = services.subscribe(db, "Dave", 100)
        check("Dave 申购获 200 份", "200" in msg, True)
        state = services.get_state(db)
        check("申购后 NAV", state["nav"], 250)
        check("申购后总份额", state["total_shares"], Fraction(500))
        check("申购后净值仍为 1/2", services.nav_per_share(state), Fraction(1, 2))
        dave_shares = services.share_balance(db, 1) if False else services.share_balance(db, 4)
        check("Dave 份额", dave_shares, Fraction(200))

        # Alice 按当前净值赎回 50 -> 注销 100 份
        services.redeem(db, 1, 50)
        state = services.get_state(db)
        check("赎回后 NAV", state["nav"], 200)
        check("Alice 剩余份额", services.share_balance(db, 1), Fraction(0))
        check("赎回后总份额", state["total_shares"], Fraction(400))
        check("赎回后净值仍 1/2", services.nav_per_share(state), Fraction(1, 2))

        print("== 3. 领款：尾差留案，退池照领，新户不分旧款 ==")
        check("Dave(新户) 对 L-1001 无资格", services.entitlement(db, "L-1001", 4), None)
        expect_error("Dave 领旧款被拒", lambda: services.claim(db, "L-1001", 4), "无分摊损失")
        # Alice 已退池仍可领
        services.claim(db, "L-1001", 1)
        info = services.entitlement(db, "L-1001", 1)
        check("Alice 领后应领清零", info["claimable"], 0)
        check("Alice 累计已领", info["claimed"], 6)
        expect_error("重复领款被拒（尾差留案）", lambda: services.claim(db, "L-1001", 1),
                     "暂无可领")

        print("== 4. 第二次回款后尾差释放 ==")
        ok, msg = services.add_recovery(db, "L-1001", "R-002", 40)
        check("R-002 入账", ok, True)
        # 累计 60：Alice 原损 34 -> floor(20.4)=20，已领 6，应补 14；
        # Bob/Carol 原损 33 -> floor(19.8)=19，尾差留案
        check("Alice 应领 20-6=14", services.entitlement(db, "L-1001", 1)["claimable"], 14)
        check("Bob 应领 floor(19.8)=19", services.entitlement(db, "L-1001", 2)["claimable"], 19)
        check("Carol 应领 floor(19.8)=19", services.entitlement(db, "L-1001", 3)["claimable"], 19)
        loan = next(x for x in services.loan_rows(db) if x["loan_no"] == "L-1001")
        # 代管未领 = 累计 60 - Alice 已领 6 = 54（含 floor 尾差 2 + 未领 46）
        check("代管未领 = 60-6 = 54", loan["custody_left"], 54)
        # 池净值不受回款影响
        check("回款后 NAV 不变", services.get_state(db)["nav"], 200)

        print("== 5. 回款幂等与退回规则 ==")
        # 同流水同内容重送：幂等，不二次入账
        ok2, msg2 = services.add_recovery(db, "L-1001", "R-002", 40)
        check("同流水重送返回幂等提示", "只入一次" in msg2, True)
        recovered = db.execute(
            "SELECT SUM(amount) AS s FROM recoveries WHERE loan_no='L-1001'"
        ).fetchone()["s"]
        check("累计回款仍为 60", recovered, 60)
        # 同流水改金额：退回
        expect_error("同流水改金额退回",
                     lambda: services.add_recovery(db, "L-1001", "R-002", 41),
                     "内容变更")
        # 累计超核销额：退回（再送 41 -> 60+41=101 > 100）
        expect_error("累计超核销额退回",
                     lambda: services.add_recovery(db, "L-1001", "R-003", 41),
                     "超过核销额")
        # 边界：送 40 恰好补齐 100，可入账
        ok3, _ = services.add_recovery(db, "L-1001", "R-003", 40)
        check("累计恰好等于核销额可入账", ok3, True)
        expect_error("此后任意回款退回",
                     lambda: services.add_recovery(db, "L-1001", "R-004", 1),
                     "超过核销额")
        # 未核销贷款回款被拒
        expect_error("未核销贷款回款被拒",
                     lambda: services.add_recovery(db, "L-9999", "R-1", 1),
                     "尚未核销")
        # 服务层直调的拒单经 HTTP 路由才会留 reject 账，留到第 11 节统一核对

        print("== 6. 核销规则 ==")
        expect_error("重复核销被拒", lambda: services.writeoff(db, "L-1001", 1), "只能核销一次")
        expect_error("非正整数被拒", lambda: services.writeoff(db, "L-2001", 0), "正整数")
        expect_error("非数字被拒", lambda: services.writeoff(db, "L-2001", "abc"), "正整数")
        expect_error("金额 >= NAV 被拒", lambda: services.writeoff(db, "L-2001", 200),
                     "小于池净资产")
        # 正常新核销 100：当前持份 Bob100/Carol100/Dave200，总 400
        services.writeoff(db, "L-2001", 100)
        check("核销后 NAV 扣减", services.get_state(db)["nav"], 100)
        loan = next(x for x in services.loan_rows(db) if x["loan_no"] == "L-2001")
        losses = {a["account_id"]: a["loss"] for a in loan["allocations"]}
        # Bob/Carol 各 25，Dave 50（整除无尾差）
        check("Bob 摊 25", losses.get(2), 25)
        check("Carol 摊 25", losses.get(3), 25)
        check("Dave 摊 50", losses.get(4), 50)

        print("== 7. 分摊余数排序（同余数按户号升序） ==")
        # 构造同余数场景：3 户等额持份、核销 100（用全新空库，避免样例数据干扰）
        app2, path2 = fresh_app()
        with app2.app_context():
            db2 = get_db()
            db2.execute("DELETE FROM claims")
            db2.execute("DELETE FROM recoveries")
            db2.execute("DELETE FROM loss_allocations")
            db2.execute("DELETE FROM loans")
            db2.execute("DELETE FROM share_ledger")
            db2.execute("DELETE FROM ledger")
            db2.execute("DELETE FROM accounts")
            db2.execute("UPDATE pool_state SET nav = 0, total_shares = '0' WHERE id = 1")
            db2.commit()
            for name in ("X", "Y", "Z"):
                services.subscribe(db2, name, 100)
            services.writeoff(db2, "W-1", 100)
            loan2 = next(x for x in services.loan_rows(db2) if x["loan_no"] == "W-1")
            got = [(a["account_id"], a["loss"]) for a in loan2["allocations"]]
            check("33/34 尾差按户号升序补给前一户",
                  [(a["account_id"], a["loss"]) for a in loan2["allocations"]],
                  [(4, 34), (5, 33), (6, 33)])
            services.writeoff(db2, "W-2", 50)
            loan2 = next(x for x in services.loan_rows(db2) if x["loan_no"] == "W-2")
            check("16/17 同余数按户号升序",
                  [(a["account_id"], a["loss"]) for a in loan2["allocations"]],
                  [(4, 17), (5, 17), (6, 16)])
            # 不等份 + 余数不同的排序（直接用纯函数验证余数大者优先）
            alloc = services._allocate(10, [(1, Fraction(1)), (2, Fraction(2)),
                                            (3, Fraction(3))], Fraction(6))
            got = [(a["account_id"], a["loss"]) for a in alloc]
            # 精确 10/6=1.67, 20/6=3.33, 30/6=5；floor 1,3,5 和 9，余 1 给余数最大的户1(.67)
            check("余数大者优先补单位", got, [(1, 2), (2, 3), (3, 5)])

        print("== 8. 一键领取与尾差守恒 ==")
        before = services.loan_rows(db)
        total_claimable = sum(a["claimable"] for l in before for a in l["allocations"])
        services.claim_all(db, 2)  # Bob
        bob_left = sum(
            a["claimable"] for l in services.loan_rows(db)
            for a in l["allocations"] if a["account_id"] == 2
        )
        check("Bob 一键领取后应领清零", bob_left, 0)
        check("Bob 本次领走总额 > 0", total_claimable > 0, True)
        # 尾差守恒：各案 floor 之和 <= 累计回款
        for loan in services.loan_rows(db):
            gross_sum = sum(a["claimed"] for a in loan["allocations"])
            assert gross_sum <= loan["recovered"], loan["loan_no"]
        print("  ✓ 各案已领合计不超过累计回款（尾差留案守恒）")
        PASS += 1

        print("== 9. 赎回边界 ==")
        expect_error("超持份赎回被拒", lambda: services.redeem(db, 3, 10**9), "上限")
        expect_error("非正整数赎回被拒", lambda: services.redeem(db, 3, 0), "正整数")
        expect_error("不存在户被拒", lambda: services.redeem(db, 999, 1), "不存在")

        print("== 10. 空池规则：每单位资产换一份 ==")
        app3, path3 = fresh_app()
        with app3.app_context():
            db3 = get_db()
            for table in ("claims", "recoveries", "loss_allocations", "loans",
                          "share_ledger", "ledger", "accounts"):
                db3.execute(f"DELETE FROM {table}")
            db3.execute("UPDATE pool_state SET nav = 0, total_shares = '0' WHERE id = 1")
            db3.commit()
            # 清空后 AUTOINCREMENT 不重置，先取真实户号
            services.subscribe(db3, "Solo", 7)
            solo_id = db3.execute(
                "SELECT id FROM accounts WHERE name='Solo'"
            ).fetchone()["id"]
            check("空池首笔 7 资产 = 7 份",
                  services.share_balance(db3, solo_id), Fraction(7))
            check("空池净值 1", services.nav_per_share(services.get_state(db3)),
                  Fraction(1))

        print("== 12. 抵押品离线清算：登记与选价期还本 ==")
        app4, path4 = fresh_app()
        with app4.app_context():
            db4 = get_db()
            for table in ("liquidation_quotes", "liquidation_repayments",
                          "liquidation_collateral", "liquidations"):
                db4.execute(f"DELETE FROM {table}")
            db4.commit()
            # 样例 NAV=150；重新登记 L-3001（本金 60 / C-1,C-2,C-3）以便独立核对
            services.register_liquidation(db4, "L-3001", 60, "C-1,C-2,C-3")
            liq = next(x for x in services.liquidation_rows(db4) if x["loan_no"] == "L-3001")
            check("样例清算登记：本金 60、3 件抵押品、待清算",
                  (liq["principal"], len(liq["collateral"]), liq["status"]),
                  (60, 3, "pending"))
            check("登记不动 NAV", services.get_state(db4)["nav"], 150)
            expect_error("重复登记被拒",
                         lambda: services.register_liquidation(db4, "L-3001", 10, "Z-1"),
                         "已登记")
            expect_error("已核销贷款不能登记清算",
                         lambda: services.register_liquidation(db4, "L-1001", 10, "Z-2"),
                         "已核销")
            expect_error("抵押品跨贷款重复登记被拒",
                         lambda: services.register_liquidation(db4, "L-5001", 10, "C-1"),
                         "已登记在贷款")
            expect_error("非正整数本金被拒",
                         lambda: services.register_liquidation(db4, "L-5002", 0, "Z-3"),
                         "正整数")
            expect_error("待清算贷款不能单独核销",
                         lambda: services.writeoff(db4, "L-3001", 10),
                         "只能在办清算时核销")

            # 非清算贷款不能走清算还本；清算贷款常规回款被引导到清算页
            expect_error("未登记清算不能还本",
                         lambda: services.add_liquidation_repayment(db4, "L-1002", "P0", 1),
                         "未登记清算")
            expect_error("清算贷款常规回款被拒",
                         lambda: services.add_recovery(db4, "L-3001", "RX", 1),
                         "清算页")

            nav_before = services.get_state(db4)["nav"]
            ok, msg = services.add_liquidation_repayment(db4, "L-3001", "P-001", 10)
            check("选价期还本入账", ok, True)
            check("还本不改 NAV（本金原已计入净资产）",
                  services.get_state(db4)["nav"], nav_before)
            check("余欠 = 60-10 = 50",
                  next(x for x in services.liquidation_rows(db4)
                       if x["loan_no"] == "L-3001")["due"], 50)
            ok2, msg2 = services.add_liquidation_repayment(db4, "L-3001", "P-001", 10)
            check("同号同额只记一次", (ok2, "只入一次" in msg2), (False, True))
            cnt = db4.execute(
                "SELECT COUNT(*) AS c FROM liquidation_repayments WHERE loan_no='L-3001'"
            ).fetchone()["c"]
            check("还本流水仍为 1 条", cnt, 1)
            expect_error("同号异额退回",
                         lambda: services.add_liquidation_repayment(db4, "L-3001", "P-001", 11),
                         "内容变更")
            expect_error("累计超余额退回",
                         lambda: services.add_liquidation_repayment(db4, "L-3001", "P-002", 51),
                         "超过登记未偿本金")
            ok3, _ = services.add_liquidation_repayment(db4, "L-3001", "P-002", 50)
            check("恰好补齐余欠可入账", ok3, True)
            check("还本结清后余欠 0",
                  next(x for x in services.liquidation_rows(db4)
                       if x["loan_no"] == "L-3001")["due"], 0)
            expect_error("结清后不能再还本",
                         lambda: services.add_liquidation_repayment(db4, "L-3001", "P-003", 1),
                         "全部还清")

            print("== 13. 还本先于成交：全部抵押品退回，不成交 ==")
            before_nav = services.get_state(db4)["nav"]
            r = services.liquidate(db4, "L-3001", [])
            check("余欠为 0 时清算结清", r["status"], "settled")
            check("无卖款/退还/核销",
                  (r["sell_price"], r["refund"], r["writeoff"]), (0, 0, 0))
            check("未售抵押品全部退回",
                  sorted(r["unsold"]), ["C-1", "C-2", "C-3"])
            check("NAV 不变", services.get_state(db4)["nav"], before_nav)

        print("== 14. 报价重叠：先最大化收回本金，再最小化件数 ==")
        app5, path5 = fresh_app()
        # 场景 A：同件多次报价互斥；先最大化收回本金，再最小化件数
        # （独立库，避免影响场景 B 的 HTTP/重启核对）
        with app5.app_context():
            db5 = get_db()
            for table in ("liquidation_quotes", "liquidation_repayments",
                          "liquidation_collateral", "liquidations"):
                db5.execute(f"DELETE FROM {table}")
            db5.commit()
            services.register_liquidation(db5, "L-6501", 100, "A-1,A-2")
            r = services.liquidate(db5, "L-6501", [
                {"quote_no": "S1", "items": "A-1", "price": 45},
                {"quote_no": "S2", "items": "A-2", "price": 30},
                {"quote_no": "S3", "items": "A-2", "price": 15},
            ])
            # 同件允许多次报价，但同一件只能卖一次：S2 与 S3 都含 A-2 不能同选；
            # 最大卖款为 S1+S2=75（件数 2），收回本金 75，缺口 25。
            check("同件不得重复卖：S2/S3 互斥",
                  (r["picked"], r["items_sold"], r["sell_price"]),
                  (["S1", "S2"], 2, 75))
            check("卖款不足余欠：缺口 25 按原规则核销",
                  (r["recovered"], r["writeoff"], r["status"]),
                  (75, 25, "shortfall"))

        # 场景 A2：收款已封顶（以余欠为限）时，再取件数最少
        app5a, path5a = fresh_app()
        with app5a.app_context():
            db5 = get_db()
            for table in ("liquidation_quotes", "liquidation_repayments",
                          "liquidation_collateral", "liquidations"):
                db5.execute(f"DELETE FROM {table}")
            db5.commit()
            services.register_liquidation(db5, "L-6502", 50, "B-1,B-2,B-3")
            r = services.liquidate(db5, "L-6502", [
                {"quote_no": "T1", "items": "B-1", "price": 30},
                {"quote_no": "T2", "items": "B-2", "price": 20},
                {"quote_no": "T3", "items": "B-3", "price": 10},
            ])
            # 任选可覆盖余欠 50，但 T1+T2（2 件）优于 T1+T2+T3（3 件）
            check("收款封顶后取件数最少（T1+T2）",
                  (r["picked"], r["items_sold"], r["recovered"]),
                  (["T1", "T2"], 2, 50))
            check("未售抵押品 B-3 结清退回", r["status"], "settled")

        # 场景 B：重叠报价组合，收款最多 + 件数最少
        app5b, path5b = fresh_app()
        with app5b.app_context():
            db5 = get_db()
            for table in ("liquidation_quotes", "liquidation_repayments",
                          "liquidation_collateral", "liquidations"):
                db5.execute(f"DELETE FROM {table}")
            db5.commit()
            services.register_liquidation(db5, "L-6001", 60, "C-1,C-2,C-3")
            services.add_liquidation_repayment(db5, "L-6001", "P-1", 20)  # 余欠 40
            quotes = [
                {"quote_no": "Q1", "items": "C-1,C-2", "price": 25},
                {"quote_no": "Q2", "items": "C-2,C-3", "price": 24},
                {"quote_no": "Q3", "items": "C-3", "price": 10},
                {"quote_no": "Q4", "items": "C-1", "price": 26},
            ]
            r = services.liquidate(db5, "L-6001", quotes)
            # 重叠报价（Q1/Q2 共用 C-2，Q2/Q3 共用 C-3，Q1/Q4 共用 C-1）不能全选
            check("收款最多：卖款 50 >= 余欠 40，收回本金上限 40",
                  (r["sell_price"], r["recovered"]), (50, 40))
            check("卖款超出余欠的部分退还借款人 10", r["refund"], 10)
            check("同等收款下件数最少：2+1=3 件",
                  r["items_sold"], 3)
            check("中标为非冲突组合 Q2+Q4",
                  sorted(r["picked"]), ["Q2", "Q4"])
            check("成交结清无缺口", (r["status"], r["writeoff"]), ("settled", 0))
            check("收回本金不重复计入 NAV：NAV 保持 150",
                  services.get_state(db5)["nav"], 150)
            # 重送只回首次结果，不重复入账
            try:
                services.liquidate(db5, "L-6001", quotes)
            except services.ServiceError as exc:
                check("重送已办清算被拒且提示只回首次结果",
                      "已办结" in str(exc), True)
            first = services.settlement_result(db5, "L-6001")
            check("首次结果可回查（中标 Q2+Q4，卖款 50）",
                  (sorted(first["picked"]), first["sell_price"]), (["Q2", "Q4"], 50))
            quotes_count = db5.execute(
                "SELECT COUNT(*) AS c FROM liquidation_quotes WHERE loan_no='L-6001'"
            ).fetchone()["c"]
            check("重送未新增报价留档", quotes_count, 4)

        print("== 15. 有缺口：按原规则核销差额，留未售抵押品待追偿 ==")
        app6, path6 = fresh_app()
        with app6.app_context():
            db6 = get_db()
            for table in ("liquidation_quotes", "liquidation_repayments",
                          "liquidation_collateral", "liquidations"):
                db6.execute(f"DELETE FROM {table}")
            db6.commit()
            services.register_liquidation(db6, "L-7001", 100, "D-1,D-2,D-3")
            services.add_liquidation_repayment(db6, "L-7001", "P-9", 10)  # 余欠 90
            before = services.get_state(db6)
            r = services.liquidate(db6, "L-7001",
                                   [{"quote_no": "X1", "items": "D-1", "price": 30}])
            check("缺口 = 余欠 90 - 收回 30 = 60",
                  (r["recovered"], r["writeoff"]), (30, 60))
            check("未售抵押品留待追偿，不退回",
                  sorted(r["unsold"]), ["D-2", "D-3"])
            after = services.get_state(db6)
            # 缺口按原规则核销：NAV 只减少缺口 60，收回本金不二次入账
            check("NAV = 150 - 60（缺口核销）", after["nav"], before["nav"] - 60)
            loan = next(x for x in services.loan_rows(db6) if x["loan_no"] == "L-7001")
            check("缺口核销进入案件分摊表（合计 60）",
                  sum(a["loss"] for a in loan["allocations"]), 60)
            liq = next(x for x in services.liquidation_rows(db6)
                       if x["loan_no"] == "L-7001")
            check("清算状态为有缺口", liq["status"], "shortfall")
            # 已办结清算（缺口已按原规则核销）的贷款，常规回款追偿仍按原规则登记
            ok_r, _ = services.add_recovery(db6, "L-7001", "R-1", 5)
            check("已办结清算的缺口案件可按原回款规则追偿", ok_r, True)

        print("== 16. 清算失败整体回滚，已入账还本照留 ==")
        app7, path7 = fresh_app()
        with app7.app_context():
            db7 = get_db()
            for table in ("liquidation_quotes", "liquidation_repayments",
                          "liquidation_collateral", "liquidations"):
                db7.execute(f"DELETE FROM {table}")
            db7.commit()
            services.register_liquidation(db7, "L-8001", 50, "E-1,E-2")
            services.add_liquidation_repayment(db7, "L-8001", "P-1", 5)
            nav_before = services.get_state(db7)["nav"]
            ledger_before = db7.execute(
                "SELECT COUNT(*) AS c FROM ledger").fetchone()["c"]
            expect_error("报价含清单外抵押品：清算失败",
                         lambda: services.liquidate(
                             db7, "L-8001",
                             [{"quote_no": "Z", "items": "E-9", "price": 10}]),
                         "不在本案抵押品清单")
            check("失败后 NAV 不变", services.get_state(db7)["nav"], nav_before)
            check("失败后无报价留档",
                  db7.execute("SELECT COUNT(*) AS c FROM liquidation_quotes"
                              ).fetchone()["c"], 0)
            liq = next(x for x in services.liquidation_rows(db7)
                       if x["loan_no"] == "L-8001")
            check("失败后仍待清算，还本流水照留",
                  (liq["status"], liq["repaid"], len(liq["repayments"])),
                  ("pending", 5, 1))
            check("失败不额外写账面流水（拒单由路由层记）",
                  db7.execute("SELECT COUNT(*) AS c FROM ledger").fetchone()["c"],
                  ledger_before)
            expect_error("未登记的清算不能直接办理",
                         lambda: services.liquidate(db7, "L-9999", []),
                         "未登记清算")
            expect_error("报价超过 12 份被拒",
                         lambda: services.liquidate(
                             db7, "L-8001",
                             [{"quote_no": f"Q{i}", "items": "E-1", "price": 1}
                              for i in range(13)]),
                         "至多 12 份")

        print("== 17. HTTP 清算页：页面展示、重送幂等与重启照查 ==")
        client4 = app5b.test_client()
        page = client4.get("/")
        check("页面含清算区块", "抵押品离线清算".encode() in page.data, True)
        resp = client4.post(
            "/liquidations/execute",
            data={"loan_no": "L-6001", "quote_no_1": "R1", "items_1": "C-1",
                  "price_1": "99"},
            follow_redirects=True,
        )
        check("HTTP 重送已办清算回首次结果",
              "只回首次结果".encode() in resp.data, True)
        check("重送回显首次中标", b"Q2" in resp.data and b"Q4" in resp.data, True)
        resp = client4.post(
            "/liquidations/register",
            data={"loan_no": "L-6001", "principal": "5", "collateral": "C-9"},
            follow_redirects=True,
        )
        check("HTTP 重复登记被拒并留账",
              "已拒单并留账".encode() in resp.data, True)

        # 重启模拟：同一路径重新 create_app 后再查，数据仍在
        app5c = create_app(database=path5b)
        with app5c.app_context():
            db5c = get_db()
            liq = next(x for x in services.liquidation_rows(db5c)
                       if x["loan_no"] == "L-6001")
            check("重启后清算结果照查",
                  (liq["status"], liq["sale_total"], liq["recovered_principal"],
                   liq["refund_amount"]),
                  ("settled", 50, 40, 10))
            check("重启后中标报价照查",
                  sorted(q["quote_no"] for q in liq["quotes"] if q["won"]),
                  ["Q2", "Q4"])
            page5c = app5c.test_client().get("/")
            check("重启后网页仍展示中标报价",
                  b"Q2" in page5c.data and b"Q4" in page5c.data, True)

        print("== 11. HTTP 冒烟（PRG + 页面数据） ==")
        client = app.test_client()
        resp = client.get("/")
        check("首页 200", resp.status_code, 200)
        check("首页含 NAV 文案", "池净资产".encode() in resp.data, True)
        resp = client.post("/writeoff", data={"loan_no": "L-WEB", "amount": "10"},
                           follow_redirects=True)
        check("HTTP 核销 200", resp.status_code, 200)
        check("页面出现新贷款号", b"L-WEB" in resp.data, True)
        resp = client.post("/recoveries",
                           data={"loan_no": "L-WEB", "serial_no": "W1", "amount": "999"},
                           follow_redirects=True)
        check("HTTP 超额回款被拒并提示", "超过核销额".encode() in resp.data, True)
        reject_count = db.execute(
            "SELECT COUNT(*) AS c FROM ledger WHERE kind='reject'"
        ).fetchone()["c"]
        check("HTTP 拒单已写入 ledger（reject 流水）", reject_count >= 1, True)
        reject_detail = db.execute(
            "SELECT detail FROM ledger WHERE kind='reject' ORDER BY id DESC LIMIT 1"
        ).fetchone()["detail"]
        check("拒单说明保留原因", "超过核销额" in reject_detail, True)
        resp = client.post("/recoveries",
                           data={"loan_no": "L-WEB", "serial_no": "W1", "amount": "5"},
                           follow_redirects=True)
        check("HTTP 正常回款入账", b"W1" in resp.data, True)
        resp = client.post("/recoveries",
                           data={"loan_no": "L-WEB", "serial_no": "W1", "amount": "5"},
                           follow_redirects=True)
        check("HTTP 重送幂等提示", "只入一次".encode() in resp.data, True)
        resp = client.post("/subscribe", data={"name": "WebUser", "amount": "10"},
                           follow_redirects=True)
        check("HTTP 申购成功", "WebUser".encode() in resp.data, True)
        resp = client.post("/admin/reset", follow_redirects=True)
        check("HTTP 重置样例", resp.status_code, 200)
        check("重置后回到样例 NAV=150",
              services.get_state(get_db())["nav"], 150)

    for p in (db_path, path2, path3, path4, path5, path5b, path6, path7):
        try:
            os.unlink(p)
        except OSError:
            pass

    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
