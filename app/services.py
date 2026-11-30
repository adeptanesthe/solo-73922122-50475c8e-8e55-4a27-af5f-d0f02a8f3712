"""业务逻辑：申赎、核销分摊、回款、领款、抵押品清算。全部金额整数、份额/比例用 Fraction。"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from fractions import Fraction

from .fractions import frac_to_text, text_to_frac

write_lock = threading.RLock()

_DIGITS = re.compile(r"^[0-9]+$")


class ServiceError(Exception):
    """业务校验失败（调用方负责 flash + 记拒单流水）。"""


def _pos_int(raw: str | int, label: str) -> int:
    if isinstance(raw, int):
        value = raw
    else:
        if raw is None or not _DIGITS.match(str(raw).strip()):
            raise ServiceError(f"{label}必须是正整数")
        value = int(str(raw).strip())
    if value <= 0:
        raise ServiceError(f"{label}必须是正整数")
    return value


def _nonempty(raw: str, label: str) -> str:
    value = (raw or "").strip()
    if not value:
        raise ServiceError(f"{label}不能为空")
    return value


# ---------- 基础读取 ----------

def get_state(db: sqlite3.Connection) -> dict:
    row = db.execute("SELECT nav, total_shares FROM pool_state WHERE id = 1").fetchone()
    return {"nav": row["nav"], "total_shares": text_to_frac(row["total_shares"])}


def _save_state(db: sqlite3.Connection, nav: int, total_shares: Fraction) -> None:
    db.execute(
        "UPDATE pool_state SET nav = ?, total_shares = ? WHERE id = 1",
        (nav, frac_to_text(total_shares)),
    )


def nav_per_share(state: dict) -> Fraction | None:
    if state["total_shares"] <= 0:
        return None
    return Fraction(state["nav"], 1) / state["total_shares"]


def share_balance(db: sqlite3.Connection, account_id: int) -> Fraction:
    row = db.execute(
        "SELECT COALESCE((SELECT balance_after FROM share_ledger "
        "WHERE account_id = ? ORDER BY id DESC LIMIT 1), '0') AS b",
        (account_id,),
    ).fetchone()
    return text_to_frac(row["b"])


def get_account(db: sqlite3.Connection, account_id: int) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()


def _get_or_create_account(db: sqlite3.Connection, name: str) -> int:
    name = _nonempty(name, "户名")
    row = db.execute("SELECT id FROM accounts WHERE name = ?", (name,)).fetchone()
    if row:
        return row["id"]
    cur = db.execute("INSERT INTO accounts (name) VALUES (?)", (name,))
    return cur.lastrowid


def _log(db: sqlite3.Connection, kind: str, ref: str, detail: str,
         amount: int | None = None) -> None:
    db.execute(
        "INSERT INTO ledger (kind, ref, amount, detail) VALUES (?, ?, ?, ?)",
        (kind, ref, amount, detail),
    )


def log_rejection(db: sqlite3.Connection, ref: str, detail: str) -> None:
    """校验失败的拒单也要留账：独立事务，不影响账面。"""
    with write_lock:
        db.execute(
            "INSERT INTO ledger (kind, ref, amount, detail) VALUES ('reject', ?, NULL, ?)",
            (ref, detail),
        )
        db.commit()


# ---------- 申购 / 赎回 ----------

def subscribe(db: sqlite3.Connection, name: str, amount_raw: str | int) -> str:
    amount = _pos_int(amount_raw, "申购金额")
    name = _nonempty(name, "户名")
    with write_lock:
        db.execute("BEGIN IMMEDIATE")
        try:
            state = get_state(db)
            account_id = _get_or_create_account(db, name)
            if state["total_shares"] <= 0:
                # 空池：每单位资产换一份
                shares = Fraction(amount)
            else:
                if state["nav"] <= 0:
                    # 理论不可达：核销额严格小于 NAV，NAV 恒为正
                    raise ServiceError("池净资产为零且仍有存量份额，无法按净值定价申购")
                shares = Fraction(amount) * state["total_shares"] / Fraction(state["nav"])
            new_total = state["total_shares"] + shares
            new_nav = state["nav"] + amount
            balance = share_balance(db, account_id) + shares
            db.execute(
                "INSERT INTO share_ledger (account_id, delta, balance_after, reason) "
                "VALUES (?, ?, ?, 'subscribe')",
                (account_id, frac_to_text(shares), frac_to_text(balance)),
            )
            _save_state(db, new_nav, new_total)
            _log(db, "subscribe", f"account:{account_id}",
                 f"{name} 申购 {amount}，获份额 {frac_to_text(shares)}", amount)
            db.commit()
            return f"申购成功：{name} 投入 {amount}，获份额 {frac_to_text(shares)}"
        except Exception:
            db.rollback()
            raise


def redeem(db: sqlite3.Connection, account_id_raw: str | int, amount_raw: str | int) -> str:
    amount = _pos_int(amount_raw, "赎回金额")
    account_id = _pos_int(account_id_raw, "户号")
    with write_lock:
        db.execute("BEGIN IMMEDIATE")
        try:
            account = get_account(db, account_id)
            if account is None:
                raise ServiceError(f"户号 {account_id} 不存在")
            state = get_state(db)
            nps = nav_per_share(state)
            if nps is None:
                raise ServiceError("池内无份额，无可赎回")
            shares = share_balance(db, account_id)
            if shares <= 0:
                raise ServiceError("该户当前无份额")
            account_value = shares * nps
            max_amount = account_value.numerator // account_value.denominator
            if amount > max_amount:
                raise ServiceError(
                    f"赎回金额超过该户可赎整数上限 {max_amount}（账户净值 {account_value}）"
                )
            if amount > state["nav"]:
                raise ServiceError("赎回金额超过池净资产")
            burned = Fraction(amount) / nps
            if burned > shares:
                raise ServiceError("赎回份额超过持有份额")
            new_total = state["total_shares"] - burned
            new_nav = state["nav"] - amount
            balance = shares - burned
            db.execute(
                "INSERT INTO share_ledger (account_id, delta, balance_after, reason) "
                "VALUES (?, ?, ?, 'redeem')",
                (account_id, frac_to_text(-burned), frac_to_text(balance)),
            )
            _save_state(db, new_nav, new_total)
            _log(db, "redeem", f"account:{account_id}",
                 f"{account['name']} 赎回 {amount}，注销份额 {frac_to_text(burned)}",
                 amount)
            db.commit()
            return f"赎回成功：{account['name']} 取回 {amount}，注销份额 {frac_to_text(burned)}"
        except Exception:
            db.rollback()
            raise


# ---------- 核销与损失分摊 ----------

def _allocate(writeoff: int, holders: list[tuple[int, Fraction]],
              total_shares: Fraction) -> list[dict]:
    """按持份比例分摊：先向下取整，余数按余数从大到小、同余数按户号升序各补一单位。"""
    raw = []
    for account_id, shares in holders:
        ratio = shares / total_shares
        exact = Fraction(writeoff) * ratio
        floor_loss = exact.numerator // exact.denominator
        remainder = exact - floor_loss
        raw.append({
            "account_id": account_id,
            "ratio": ratio,
            "exact": exact,
            "loss": floor_loss,
            "remainder": remainder,
        })
    allocated = sum(item["loss"] for item in raw)
    leftover = writeoff - allocated
    # 余数大的优先；同余数户号升序
    ordered = sorted(raw, key=lambda item: (-item["remainder"], item["account_id"]))
    for item in ordered[:leftover]:
        item["loss"] += 1
    assert sum(item["loss"] for item in raw) == writeoff
    return raw


def writeoff(db: sqlite3.Connection, loan_no_raw: str, amount_raw: str | int) -> str:
    loan_no = _nonempty(loan_no_raw, "贷款号")
    amount = _pos_int(amount_raw, "核销金额")
    with write_lock:
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("SELECT 1 FROM loans WHERE loan_no = ?", (loan_no,)).fetchone():
                raise ServiceError(f"贷款 {loan_no} 已核销，每笔只能核销一次")
            liq = db.execute(
                "SELECT status FROM liquidations WHERE loan_no = ?", (loan_no,)
            ).fetchone()
            if liq is not None:
                raise ServiceError(
                    f"贷款 {loan_no} 已登记清算，只能在办清算时核销"
                )
            state = get_state(db)
            if amount >= state["nav"]:
                raise ServiceError(
                    f"核销金额必须小于池净资产（当前净资产 {state['nav']}）"
                )
            holders_rows = db.execute(
                "SELECT a.id AS id, "
                "  (SELECT balance_after FROM share_ledger s WHERE s.account_id = a.id "
                "   ORDER BY s.id DESC LIMIT 1) AS bal "
                "FROM accounts a"
            ).fetchall()
            holders = [
                (r["id"], text_to_frac(r["bal"]))
                for r in holders_rows
                if r["bal"] is not None and text_to_frac(r["bal"]) > 0
            ]
            if not holders:
                raise ServiceError("池内无持份户，无法分摊核销损失")
            allocations = _allocate(amount, holders, state["total_shares"])
            db.execute(
                "INSERT INTO loans (loan_no, writeoff_amount) VALUES (?, ?)",
                (loan_no, amount),
            )
            for item in allocations:
                db.execute(
                    "INSERT INTO loss_allocations (loan_no, account_id, loss, share_ratio) "
                    "VALUES (?, ?, ?, ?)",
                    (loan_no, item["account_id"], item["loss"],
                     frac_to_text(item["ratio"])),
                )
            _save_state(db, state["nav"] - amount, state["total_shares"])
            detail = "，".join(
                f"户{item['account_id']}摊 {item['loss']}" for item in allocations
            )
            _log(db, "writeoff", loan_no,
                 f"核销 {amount}（净资产 {state['nav']} -> {state['nav'] - amount}）：{detail}",
                 amount)
            db.commit()
            return f"核销成功：贷款 {loan_no} 金额 {amount}，{detail}"
        except Exception:
            db.rollback()
            raise


# ---------- 回款（追回款单独入账，不计净值） ----------

def add_recovery(db: sqlite3.Connection, loan_no_raw: str, serial_raw: str,
                 amount_raw: str | int) -> tuple[bool, str]:
    """返回 (是否入账, 消息)。重复流水是幂等忽略而非错误。"""
    loan_no = _nonempty(loan_no_raw, "贷款号")
    serial_no = _nonempty(serial_raw, "流水号")
    amount = _pos_int(amount_raw, "回款金额")
    with write_lock:
        db.execute("BEGIN IMMEDIATE")
        try:
            liq = db.execute(
                "SELECT status FROM liquidations WHERE loan_no = ?", (loan_no,)
            ).fetchone()
            if liq is not None and liq["status"] == "pending":
                # 清算尚未办结：还本须在清算页按流水号登记，以便与成交同口径结算。
                # 已办结（结清/有缺口）的贷款若已按缺口核销，仍可按原回款规则追偿。
                raise ServiceError(
                    f"贷款 {loan_no} 已登记清算且尚未办结，请在清算页按流水号登记还本"
                )
            loan = db.execute(
                "SELECT writeoff_amount FROM loans WHERE loan_no = ?", (loan_no,)
            ).fetchone()
            if loan is None:
                raise ServiceError(f"贷款 {loan_no} 尚未核销，不能登记回款")
            dup = db.execute(
                "SELECT amount FROM recoveries WHERE loan_no = ? AND serial_no = ?",
                (loan_no, serial_no),
            ).fetchone()
            if dup is not None:
                if dup["amount"] == amount:
                    # 同流水同内容重送：幂等，不二次入账、不记拒单
                    db.rollback()
                    return False, (
                        f"流水 {serial_no} 已登记且金额相同，重复报送只入一次，账面照旧"
                    )
                raise ServiceError(
                    f"流水 {serial_no} 已登记金额 {dup['amount']}，"
                    "报送内容变更，整笔退回，账面照旧"
                )
            recovered = db.execute(
                "SELECT COALESCE(SUM(amount), 0) AS s FROM recoveries WHERE loan_no = ?",
                (loan_no,),
            ).fetchone()["s"]
            if recovered + amount > loan["writeoff_amount"]:
                raise ServiceError(
                    f"累计回款 {recovered + amount} 将超过核销额 "
                    f"{loan['writeoff_amount']}，整笔退回，账面照旧"
                )
            db.execute(
                "INSERT INTO recoveries (loan_no, serial_no, amount) VALUES (?, ?, ?)",
                (loan_no, serial_no, amount),
            )
            _log(db, "recovery", f"{loan_no}/{serial_no}",
                 f"回款 {amount} 入追回款代管账（不计入池净值），"
                 f"本案累计 {recovered + amount}/{loan['writeoff_amount']}",
                 amount)
            db.commit()
            return True, (
                f"回款入账：贷款 {loan_no} 流水 {serial_no} 金额 {amount}，"
                f"本案累计 {recovered + amount}/{loan['writeoff_amount']}（代管，不计净值）"
            )
        except Exception:
            db.rollback()
            raise


# ---------- 领款 ----------

def entitlement(db: sqlite3.Connection, loan_no: str, account_id: int) -> dict | None:
    row = db.execute(
        "SELECT la.loss, la.share_ratio, l.writeoff_amount, "
        "  COALESCE((SELECT SUM(amount) FROM recoveries r WHERE r.loan_no = l.loan_no), 0) AS recovered, "
        "  COALESCE((SELECT amount FROM claims c WHERE c.loan_no = l.loan_no "
        "            AND c.account_id = ?), 0) AS claimed "
        "FROM loss_allocations la JOIN loans l ON l.loan_no = la.loan_no "
        "WHERE la.loan_no = ? AND la.account_id = ?",
        (account_id, loan_no, account_id),
    ).fetchone()
    if row is None:
        return None
    # 可领 = floor(累计回款 × 原损失占比) - 已领；尾差留在本案
    ratio = Fraction(row["loss"], row["writeoff_amount"])
    gross = (row["recovered"] * ratio).numerator // (row["recovered"] * ratio).denominator
    claimable = gross - row["claimed"]
    return {
        "loss": row["loss"],
        "ratio": text_to_frac(row["share_ratio"]),
        "recovered": row["recovered"],
        "writeoff_amount": row["writeoff_amount"],
        "claimed": row["claimed"],
        "claimable": claimable,
    }


def claim(db: sqlite3.Connection, loan_no_raw: str, account_id_raw: str | int) -> str:
    loan_no = _nonempty(loan_no_raw, "贷款号")
    account_id = _pos_int(account_id_raw, "户号")
    with write_lock:
        db.execute("BEGIN IMMEDIATE")
        try:
            account = get_account(db, account_id)
            if account is None:
                raise ServiceError(f"户号 {account_id} 不存在")
            info = entitlement(db, loan_no, account_id)
            if info is None:
                raise ServiceError(f"户 {account_id} 在贷款 {loan_no} 中无分摊损失，新份额不分旧款")
            if info["claimable"] <= 0:
                raise ServiceError("暂无可领金额（尾差留在本案，待后续回款）")
            amount = info["claimable"]
            db.execute(
                "INSERT INTO claims (loan_no, account_id, amount) VALUES (?, ?, ?) "
                "ON CONFLICT(loan_no, account_id) DO UPDATE SET amount = amount + excluded.amount",
                (loan_no, account_id, amount),
            )
            _log(db, "claim", f"{loan_no}/account:{account_id}",
                 f"{account['name']} 领回 {amount}（本案累计已领 {info['claimed'] + amount}）",
                 amount)
            db.commit()
            return f"领款成功：{account['name']} 就贷款 {loan_no} 领回 {amount}"
        except Exception:
            db.rollback()
            raise


def claim_all(db: sqlite3.Connection, account_id_raw: str | int) -> str:
    account_id = _pos_int(account_id_raw, "户号")
    with write_lock:
        db.execute("BEGIN IMMEDIATE")
        try:
            account = get_account(db, account_id)
            if account is None:
                raise ServiceError(f"户号 {account_id} 不存在")
            loans = [r["loan_no"] for r in db.execute(
                "SELECT loan_no FROM loss_allocations WHERE account_id = ? ORDER BY loan_no",
                (account_id,),
            ).fetchall()]
            paid_total = 0
            parts = []
            for loan_no in loans:
                info = entitlement(db, loan_no, account_id)
                if info and info["claimable"] > 0:
                    amount = info["claimable"]
                    db.execute(
                        "INSERT INTO claims (loan_no, account_id, amount) VALUES (?, ?, ?) "
                        "ON CONFLICT(loan_no, account_id) DO UPDATE SET "
                        "amount = amount + excluded.amount",
                        (loan_no, account_id, amount),
                    )
                    _log(db, "claim", f"{loan_no}/account:{account_id}",
                         f"{account['name']} 领回 {amount}（一键领取）", amount)
                    paid_total += amount
                    parts.append(f"{loan_no}: {amount}")
            if paid_total == 0:
                raise ServiceError("暂无可领金额（尾差留在本案，待后续回款）")
            db.commit()
            return f"一键领取成功，共 {paid_total}（" + "；".join(parts) + "）"
        except Exception:
            db.rollback()
            raise


# ---------- 抵押品离线清算 ----------
#
# 口径说明：
# * 登记清算只是把“尚未核销的贷款 + 已计入 NAV 的未偿本金 + 抵押品编号”建档，不动账面。
# * 选价期间可凭流水号登记还本：同号同额幂等、异额退回、累计不得超过登记本金；
#   未偿本金本就计入 NAV，还本只是“贷款资产→现金”的等额置换，NAV 不变，
#   因此收回的本金不会因清算或还本被二次计入净资产。
# * 成交以入账时（事务内重读）的余欠定方案：先最大化收回本金（以余欠为限），
#   再最小化卖出件数；整包成交，同一件只能卖一次。
# * 多收卖款退还借款人；结清则未售抵押品退回借款人；有缺口按原 writeoff 规则核销差额。
# * 成交、退还、核销同一事务入账；清算失败整体回滚，选价期已入账还本照留。
# * 重送已办清算只回首次结果，不重复入账。


def _parse_items(raw_items) -> list[str]:
    """报价所含抵押品：接受编号列表或逗号/空白分隔的文本，去重保序。"""
    if isinstance(raw_items, str):
        parts = re.split(r"[,，\s]+", raw_items.strip())
    else:
        parts = list(raw_items)
    items: list[str] = []
    seen: set[str] = set()
    for part in parts:
        no = str(part).strip()
        if not no:
            continue
        if no in seen:
            raise ServiceError(f"同一报价内抵押品编号 {no} 重复")
        seen.add(no)
        items.append(no)
    if not items:
        raise ServiceError("每份报价至少要含一件抵押品")
    return items


def _parse_quotes(raw_quotes) -> list[dict]:
    """raw_quotes: [{quote_no, items, price}]，至多 12 份，报价号唯一，价格正整数。"""
    if not raw_quotes:
        raise ServiceError("清算至少要提交一份报价")
    if len(raw_quotes) > 12:
        raise ServiceError(f"每次清算至多 12 份报价（本次 {len(raw_quotes)} 份）")
    quotes: list[dict] = []
    seen: set[str] = set()
    for idx, raw in enumerate(raw_quotes, start=1):
        quote_no = _nonempty(raw.get("quote_no"), f"第 {idx} 份报价的报价号")
        if quote_no in seen:
            raise ServiceError(f"报价号 {quote_no} 重复")
        seen.add(quote_no)
        items = _parse_items(raw.get("items"))
        price = _pos_int(raw.get("price"), f"报价 {quote_no} 的整包价格")
        quotes.append({"quote_no": quote_no, "items": items, "price": price})
    return quotes


def _plan_sale(quotes: list[dict], available: set[str], due: int) -> dict:
    """纯函数选价：整包成交、同一件只卖一次。

    先让收回本金最多（以余欠 due 为限）——卖款 min(总价, due) 计入收回；
    再让卖出件数最少。同等条件下按提交顺序（报价号）稳定取舍。
    """
    n = len(quotes)
    best_masks: list[int] | None = None
    best_key: tuple[int, int] | None = None  # (-收回本金, 件数)
    for mask in range(1, 1 << n):
        sold: set[str] = set()
        price_sum = 0
        count = 0
        conflict = False
        for i in range(n):
            if not (mask >> i) & 1:
                continue
            q = quotes[i]
            for item in q["items"]:
                if item not in available or item in sold:
                    conflict = True
                    break
                sold.add(item)
            if conflict:
                break
            price_sum += q["price"]
            count += len(q["items"])
        if conflict:
            continue
        recovered = min(price_sum, due)
        key = (-recovered, count)
        if best_key is None or key < best_key:
            best_key = key
            best_masks = [mask]
        elif key == best_key:
            best_masks.append(mask)
    if best_key is None:
        return {"picked": [], "sell_price": 0, "recovered": 0, "items": [],
                "items_sold": 0}
    # 同等最优时取提交顺序靠前的组合（按首次出现的报价序号列表字典序）
    def order(mask: int) -> tuple[int, ...]:
        return tuple(i for i in range(n) if (mask >> i) & 1)
    mask = min(best_masks, key=order) if best_masks else 0
    picked = [quotes[i] for i in range(n) if (mask >> i) & 1]
    items = [item for q in picked for item in q["items"]]
    sell_price = sum(q["price"] for q in picked)
    return {
        "picked": picked,
        "sell_price": sell_price,
        "recovered": min(sell_price, due),
        "items": items,
        "items_sold": len(items),
    }


def register_liquidation(db: sqlite3.Connection, loan_no_raw: str, principal_raw: str | int,
                         collateral_raw) -> str:
    loan_no = _nonempty(loan_no_raw, "贷款号")
    principal = _pos_int(principal_raw, "未偿本金")
    items = _parse_items(collateral_raw)
    with write_lock:
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("SELECT 1 FROM loans WHERE loan_no = ?", (loan_no,)).fetchone():
                raise ServiceError(f"贷款 {loan_no} 已核销，不能再登记清算")
            if db.execute("SELECT 1 FROM liquidations WHERE loan_no = ?",
                          (loan_no,)).fetchone():
                raise ServiceError(f"贷款 {loan_no} 已登记清算，每笔只能登记一次")
            # 抵押品编号全局唯一（跨贷款也不允许重复，避免一物二卖）
            for item in items:
                dup = db.execute(
                    "SELECT loan_no FROM liquidation_collateral WHERE collateral_no = ?",
                    (item,),
                ).fetchone()
                if dup is not None:
                    raise ServiceError(
                        f"抵押品 {item} 已登记在贷款 {dup['loan_no']} 名下，不能重复抵押"
                    )
            db.execute(
                "INSERT INTO liquidations (loan_no, principal) VALUES (?, ?)",
                (loan_no, principal),
            )
            for item in items:
                db.execute(
                    "INSERT INTO liquidation_collateral (loan_no, collateral_no) "
                    "VALUES (?, ?)",
                    (loan_no, item),
                )
            _log(db, "liquidation_register", loan_no,
                 f"登记清算：未偿本金 {principal}（已计入 NAV，登记不扣账），"
                 f"抵押品 {len(items)} 件（{', '.join(items)}）", principal)
            db.commit()
            return (f"清算登记成功：贷款 {loan_no}，未偿本金 {principal}，"
                    f"抵押品 {len(items)} 件")
        except Exception:
            db.rollback()
            raise


def add_liquidation_repayment(db: sqlite3.Connection, loan_no_raw: str, serial_raw: str,
                              amount_raw: str | int) -> tuple[bool, str]:
    """选价期间还本：返回 (是否入账, 消息)。同号同额幂等；异额/超额退回并留拒单账。"""
    loan_no = _nonempty(loan_no_raw, "贷款号")
    serial_no = _nonempty(serial_raw, "流水号")
    amount = _pos_int(amount_raw, "还本金额")
    with write_lock:
        db.execute("BEGIN IMMEDIATE")
        try:
            liq = db.execute(
                "SELECT principal, status FROM liquidations WHERE loan_no = ?", (loan_no,)
            ).fetchone()
            if liq is None:
                raise ServiceError(f"贷款 {loan_no} 未登记清算，不能登记清算还本")
            if liq["status"] != "pending":
                raise ServiceError(f"贷款 {loan_no} 的清算已办结，不能再登记还本")
            dup = db.execute(
                "SELECT amount FROM liquidation_repayments "
                "WHERE loan_no = ? AND serial_no = ?",
                (loan_no, serial_no),
            ).fetchone()
            if dup is not None:
                if dup["amount"] == amount:
                    db.rollback()
                    return False, (
                        f"流水 {serial_no} 已登记且金额相同，重复报送只入一次，账面照旧"
                    )
                raise ServiceError(
                    f"流水 {serial_no} 已登记金额 {dup['amount']}，报送内容变更，整笔退回，账面照旧"
                )
            paid = db.execute(
                "SELECT COALESCE(SUM(amount), 0) AS s FROM liquidation_repayments "
                "WHERE loan_no = ?", (loan_no,),
            ).fetchone()["s"]
            if paid >= liq["principal"]:
                raise ServiceError(
                    f"贷款 {loan_no} 本金已全部还清（余欠 0），不能再登记还本"
                )
            if paid + amount > liq["principal"]:
                raise ServiceError(
                    f"累计还本 {paid + amount} 将超过登记未偿本金 {liq['principal']}，整笔退回，账面照旧"
                )
            # 未偿本金本就计入 NAV：还本只是“贷款资产→现金”等额置换，NAV 不变，
            # 因此这里既不增也不减 NAV，避免把收回的本金重复计入净资产。
            db.execute(
                "INSERT INTO liquidation_repayments (loan_no, serial_no, amount) "
                "VALUES (?, ?, ?)",
                (loan_no, serial_no, amount),
            )
            _log(db, "liquidation_repayment", f"{loan_no}/{serial_no}",
                 f"选价期还本 {amount}：冲减该笔未偿本金（本金已计入 NAV，NAV 不变），"
                 f"本案累计还本 {paid + amount}/{liq['principal']}",
                 amount)
            db.commit()
            return True, (
                f"还本入账：贷款 {loan_no} 流水 {serial_no} 金额 {amount}，"
                f"本案累计还本 {paid + amount}/{liq['principal']}"
            )
        except Exception:
            db.rollback()
            raise


def _liquidate_core(db: sqlite3.Connection, loan_no: str, raw_quotes) -> dict:
    """在已开启的事务内执行清算；调用方负责提交/回滚与拒绝留账。"""
    liq = db.execute(
        "SELECT * FROM liquidations WHERE loan_no = ?", (loan_no,)
    ).fetchone()
    if liq is None:
        raise ServiceError(f"贷款 {loan_no} 未登记清算，不能办理清算")
    if liq["status"] != "pending":
        raise ServiceError(f"贷款 {loan_no} 的清算已办结，重送只回首次结果")
    collateral = [r["collateral_no"] for r in db.execute(
        "SELECT collateral_no FROM liquidation_collateral WHERE loan_no = ? "
        "ORDER BY id", (loan_no,),
    ).fetchall()]
    available = set(collateral)

    paid = db.execute(
        "SELECT COALESCE(SUM(amount), 0) AS s FROM liquidation_repayments "
        "WHERE loan_no = ?", (loan_no,),
    ).fetchone()["s"]
    due = liq["principal"] - paid  # 入账时（事务内）的余欠

    if due == 0:
        # 选价期还本已结清：无需成交，抵押品全部退回借款人（报价可留档，但一律不中标）。
        quote_list = _parse_quotes(raw_quotes) if raw_quotes else []
        for q in quote_list:
            for item in q["items"]:
                if item not in available:
                    raise ServiceError(
                        f"报价 {q['quote_no']} 含不在本案抵押品清单内的编号 {item}"
                    )
        for q in quote_list:
            db.execute(
                "INSERT INTO liquidation_quotes "
                "(loan_no, quote_no, items_json, price, won) VALUES (?, ?, ?, ?, 0)",
                (loan_no, q["quote_no"],
                 json.dumps(q["items"], ensure_ascii=False), q["price"]),
            )
        db.execute(
            "UPDATE liquidations SET status = 'settled', sale_total = 0, "
            "recovered_principal = 0, refund_amount = 0, writeoff_amount = 0, "
            "items_sold = 0, unsold_json = ?, "
            "executed_at = datetime('now') WHERE loan_no = ?",
            (json.dumps(collateral, ensure_ascii=False), loan_no),
        )
        _log(db, "liquidation", loan_no,
             f"清算结清：选价期还本已覆盖全部本金 {liq['principal']}，无需成交，"
             f"退回全部抵押品 {len(collateral)} 件（{', '.join(collateral)}）", 0)
        return {
            "loan_no": loan_no, "status": "settled", "sell_price": 0,
            "recovered": 0, "refund": 0, "writeoff": 0, "items_sold": 0,
            "unsold": collateral, "picked": [],
            "nav_after": get_state(db)["nav"],
        }

    quotes = _parse_quotes(raw_quotes)
    for q in quotes:
        for item in q["items"]:
            if item not in available:
                raise ServiceError(
                    f"报价 {q['quote_no']} 含不在本案抵押品清单内的编号 {item}"
                )

    plan = _plan_sale(quotes, available, due)
    picked = plan["picked"]
    if not picked:
        raise ServiceError("所选报价无法整包成交（报价为空或均不合法）")

    sell_price = plan["sell_price"]
    recovered = plan["recovered"]            # 收回本金，以余欠为限
    surplus = sell_price - recovered         # 多收卖款
    shortfall = due - recovered              # 缺口
    items_sold = plan["items_sold"]
    unsold = [c for c in collateral if c not in set(plan["items"])]

    # 落报价留档（含中标标记）
    for q in quotes:
        won = 1 if any(q is p for p in picked) else 0
        db.execute(
            "INSERT INTO liquidation_quotes (loan_no, quote_no, items_json, price, won) "
            "VALUES (?, ?, ?, ?, ?)",
            (loan_no, q["quote_no"], json.dumps(q["items"], ensure_ascii=False),
             q["price"], won),
        )

    # 收回的本金不重复计入净资产：卖款中的收回本金部分本来就仍在本案未偿本金里
    # （未偿本金一直计入 NAV），所以成交只做“抵押品→现金”的形态转换，NAV 不因收回
    # 本金而增加；多收的卖款退给借款人，也不计入池资产。真正影响 NAV 的只有缺口核销。
    state = get_state(db)
    new_nav = state["nav"]

    # 有缺口：按原核销规则把差额作为损失核销（分摊给当前持份户并扣 NAV）
    writeoff_amount = 0
    if shortfall > 0:
        writeoff_amount = shortfall
        holders_rows = db.execute(
            "SELECT a.id AS id, "
            "  (SELECT balance_after FROM share_ledger s WHERE s.account_id = a.id "
            "   ORDER BY s.id DESC LIMIT 1) AS bal FROM accounts a"
        ).fetchall()
        holders = [
            (r["id"], text_to_frac(r["bal"]))
            for r in holders_rows
            if r["bal"] is not None and text_to_frac(r["bal"]) > 0
        ]
        if not holders:
            raise ServiceError("池内无持份户，无法分摊清算缺口")
        if writeoff_amount >= new_nav:
            raise ServiceError(
                f"清算缺口 {writeoff_amount} 不小于池净资产 {new_nav}，无法按原规则核销"
            )
        allocations = _allocate(writeoff_amount, holders, state["total_shares"])
        db.execute(
            "INSERT INTO loans (loan_no, writeoff_amount) VALUES (?, ?)",
            (loan_no, writeoff_amount),
        )
        for item in allocations:
            db.execute(
                "INSERT INTO loss_allocations (loan_no, account_id, loss, share_ratio) "
                "VALUES (?, ?, ?, ?)",
                (loan_no, item["account_id"], item["loss"],
                 frac_to_text(item["ratio"])),
            )
        new_nav -= writeoff_amount
        _save_state(db, new_nav, state["total_shares"])
        detail = "，".join(f"户{i['account_id']}摊 {i['loss']}" for i in allocations)
        _log(db, "writeoff", loan_no,
             f"清算缺口 {writeoff_amount} 按原规则核销（NAV -> {new_nav}）：{detail}",
             writeoff_amount)

    status = "settled" if shortfall == 0 else "shortfall"
    db.execute(
        "UPDATE liquidations SET status = ?, sale_total = ?, recovered_principal = ?, "
        "refund_amount = ?, writeoff_amount = ?, items_sold = ?, unsold_json = ?, "
        "executed_at = datetime('now') WHERE loan_no = ?",
        (status, sell_price, recovered, surplus, writeoff_amount, items_sold,
         json.dumps(unsold, ensure_ascii=False), loan_no),
    )
    detail_parts = [
        f"中标 {'/'.join(q['quote_no'] for q in picked)} 卖款 {sell_price}",
        f"收回本金 {recovered}",
    ]
    if surplus:
        detail_parts.append(f"退还借款人 {surplus}")
    if shortfall:
        detail_parts.append(f"核销缺口 {shortfall}")
    if unsold:
        detail_parts.append(f"未售 {'/'.join(unsold)} 留待追偿")
    _log(db, "liquidation", loan_no,
         f"清算 {'结清' if status == 'settled' else '有缺口'}：" + "；".join(detail_parts),
         sell_price)
    return {
        "loan_no": loan_no, "status": status, "sell_price": sell_price,
        "recovered": recovered, "refund": surplus, "writeoff": shortfall,
        "items_sold": items_sold, "unsold": unsold,
        "picked": [q["quote_no"] for q in picked], "nav_after": new_nav,
    }


def liquidate(db: sqlite3.Connection, loan_no_raw: str, raw_quotes) -> dict:
    """办理清算；失败整体回滚（选价期已入账还本在独立事务中，照留）。"""
    loan_no = _nonempty(loan_no_raw, "贷款号")
    with write_lock:
        db.execute("BEGIN IMMEDIATE")
        try:
            result = _liquidate_core(db, loan_no, raw_quotes)
            db.commit()
            return result
        except Exception:
            db.rollback()
            raise


def settlement_result(db: sqlite3.Connection, loan_no: str) -> dict | None:
    """已办结清算的首次结果（供重送幂等回显）。"""
    liq = db.execute(
        "SELECT * FROM liquidations WHERE loan_no = ?", (loan_no,)
    ).fetchone()
    if liq is None or liq["status"] == "pending":
        return None
    won = [r["quote_no"] for r in db.execute(
        "SELECT quote_no FROM liquidation_quotes WHERE loan_no = ? AND won = 1 "
        "ORDER BY id", (loan_no,),
    ).fetchall()]
    return {
        "loan_no": loan_no, "status": liq["status"], "sell_price": liq["sale_total"],
        "recovered": liq["recovered_principal"], "refund": liq["refund_amount"],
        "writeoff": liq["writeoff_amount"], "items_sold": liq["items_sold"],
        "unsold": json.loads(liq["unsold_json"]),
        "picked": won, "executed_at": liq["executed_at"],
    }


# ---------- 看板查询 ----------

def account_rows(db: sqlite3.Connection) -> list[dict]:
    state = get_state(db)
    nps = nav_per_share(state)
    rows = db.execute(
        "SELECT a.id, a.name, a.created_at, "
        "  COALESCE((SELECT balance_after FROM share_ledger s WHERE s.account_id = a.id "
        "            ORDER BY s.id DESC LIMIT 1), '0') AS bal "
        "FROM accounts a ORDER BY a.id"
    ).fetchall()
    result = []
    for r in rows:
        shares = text_to_frac(r["bal"])
        if nps is not None and shares > 0:
            value = shares * nps
            value_text = f"{frac_to_text(value)} ≈ {value.numerator // value.denominator}（可取整上限）"
        else:
            value = Fraction(0)
            value_text = "0"
        result.append({
            "id": r["id"], "name": r["name"], "shares": shares,
            "value": value, "value_text": value_text,
            "created_at": r["created_at"],
        })
    return result


def loan_rows(db: sqlite3.Connection) -> list[dict]:
    loans = db.execute(
        "SELECT l.loan_no, l.writeoff_amount, "
        "  COALESCE((SELECT SUM(amount) FROM recoveries r WHERE r.loan_no = l.loan_no), 0) AS recovered "
        "FROM loans l ORDER BY l.loan_no"
    ).fetchall()
    out = []
    for loan in loans:
        allocs = db.execute(
            "SELECT la.account_id, a.name, la.loss, la.share_ratio, "
            "  COALESCE(c.amount, 0) AS claimed "
            "FROM loss_allocations la JOIN accounts a ON a.id = la.account_id "
            "LEFT JOIN claims c ON c.loan_no = la.loan_no AND c.account_id = la.account_id "
            "WHERE la.loan_no = ? ORDER BY la.account_id",
            (loan["loan_no"],),
        ).fetchall()
        alloc_view = []
        for al in allocs:
            ratio = Fraction(al["loss"], loan["writeoff_amount"])
            gross = (loan["recovered"] * ratio)
            gross_floor = gross.numerator // gross.denominator
            alloc_view.append({
                "account_id": al["account_id"], "name": al["name"],
                "loss": al["loss"], "ratio": text_to_frac(al["share_ratio"]),
                "claimed": al["claimed"],
                "claimable": gross_floor - al["claimed"],
            })
        out.append({
            "loan_no": loan["loan_no"],
            "writeoff_amount": loan["writeoff_amount"],
            "recovered": loan["recovered"],
            "custody_left": loan["recovered"]
                - sum(al["claimed"] for al in alloc_view),
            "allocations": alloc_view,
        })
    return out


def recovery_rows(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT loan_no, serial_no, amount, created_at "
        "FROM recoveries ORDER BY id"
    ).fetchall()


def ledger_rows(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT id, kind, ref, amount, detail, created_at FROM ledger ORDER BY id"
    ).fetchall()


def liquidation_rows(db: sqlite3.Connection) -> list[dict]:
    """清算看板：每笔贷款的抵押品、选价期还本、最近一次留档报价与清算结果。"""
    rows = db.execute(
        "SELECT * FROM liquidations ORDER BY id DESC"
    ).fetchall()
    out = []
    for liq in rows:
        collateral = [r["collateral_no"] for r in db.execute(
            "SELECT collateral_no FROM liquidation_collateral WHERE loan_no = ? "
            "ORDER BY id", (liq["loan_no"],),
        ).fetchall()]
        repaid = db.execute(
            "SELECT COALESCE(SUM(amount), 0) AS s FROM liquidation_repayments "
            "WHERE loan_no = ?", (liq["loan_no"],),
        ).fetchone()["s"]
        repayments = db.execute(
            "SELECT serial_no, amount, created_at FROM liquidation_repayments "
            "WHERE loan_no = ? ORDER BY id", (liq["loan_no"],),
        ).fetchall()
        quotes = db.execute(
            "SELECT quote_no, items_json, price, won FROM liquidation_quotes "
            "WHERE loan_no = ? ORDER BY id", (liq["loan_no"],),
        ).fetchall()
        out.append({
            "loan_no": liq["loan_no"],
            "principal": liq["principal"],
            "status": liq["status"],
            "repaid": repaid,
            "due": liq["principal"] - repaid,
            "collateral": collateral,
            "repayments": repayments,
            "quotes": [
                {"quote_no": q["quote_no"], "items": json.loads(q["items_json"]),
                 "price": q["price"], "won": bool(q["won"])}
                for q in quotes
            ],
            "sale_total": liq["sale_total"],
            "recovered_principal": liq["recovered_principal"],
            "refund_amount": liq["refund_amount"],
            "writeoff_amount": liq["writeoff_amount"],
            "items_sold": liq["items_sold"],
            "unsold": json.loads(liq["unsold_json"]),
            "executed_at": liq["executed_at"],
            "created_at": liq["created_at"],
            "can_quote": liq["status"] == "pending",
        })
    return out
