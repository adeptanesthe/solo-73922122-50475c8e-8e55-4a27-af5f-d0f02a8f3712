"""HTTP 路由：全部写操作 POST + PRG，校验失败记拒单流水后回首页提示。"""
from __future__ import annotations

from flask import Blueprint, flash, redirect, render_template, request, url_for

from . import services
from .db import get_db
from .fractions import frac_decimal, frac_to_text
from .sample import seed_sample

bp = Blueprint("main", __name__)

_KIND_LABEL = {
    "subscribe": "申购", "redeem": "赎回", "writeoff": "核销",
    "recovery": "回款", "claim": "领款", "reject": "拒单",
    "liquidation_register": "清算登记", "liquidation_repayment": "清算还本",
    "liquidation": "清算成交",
}


@bp.app_template_filter("ft")
def _ft(value) -> str:
    return frac_to_text(value)


@bp.app_template_filter("fd")
def _fd(value) -> str:
    return frac_decimal(value)


@bp.app_template_filter("kind_label")
def _kind_label(value: str) -> str:
    return _KIND_LABEL.get(value, value)


@bp.route("/")
def index():
    db = get_db()
    state = services.get_state(db)
    nps = services.nav_per_share(state)
    return render_template(
        "index.html",
        state=state,
        nps=nps,
        accounts=services.account_rows(db),
        loans=services.loan_rows(db),
        recoveries=services.recovery_rows(db),
        liquidations=services.liquidation_rows(db),
        ledger=services.ledger_rows(db),
    )


def _handle(service_call, ref: str, anchor: str):
    db = get_db()
    try:
        result = service_call(db)
        # 回款接口返回 (是否入账, 消息)；其余接口直接返回消息字符串
        if isinstance(result, tuple):
            inserted, message = result
            flash(message, "ok" if inserted else "info")
        else:
            flash(result, "ok")
    except services.ServiceError as exc:
        services.log_rejection(db, ref, str(exc))
        flash(f"已拒单并留账：{exc}", "err")
    return redirect(url_for("main.index") + anchor)


@bp.route("/subscribe", methods=["POST"])
def subscribe():
    return _handle(
        lambda db: services.subscribe(
            db, request.form.get("name", ""), request.form.get("amount", "")
        ),
        f"subscribe:{request.form.get('name', '')}", "#pool",
    )


@bp.route("/redeem", methods=["POST"])
def redeem():
    return _handle(
        lambda db: services.redeem(
            db, request.form.get("account_id", ""), request.form.get("amount", "")
        ),
        f"redeem:account:{request.form.get('account_id', '')}", "#accounts",
    )


@bp.route("/writeoff", methods=["POST"])
def writeoff():
    return _handle(
        lambda db: services.writeoff(
            db, request.form.get("loan_no", ""), request.form.get("amount", "")
        ),
        f"writeoff:{request.form.get('loan_no', '')}", "#loans",
    )


@bp.route("/recoveries", methods=["POST"])
def recoveries():
    return _handle(
        lambda db: services.add_recovery(
            db, request.form.get("loan_no", ""),
            request.form.get("serial_no", ""), request.form.get("amount", ""),
        )[1],
        f"recovery:{request.form.get('loan_no', '')}/{request.form.get('serial_no', '')}",
        "#recoveries",
    )


@bp.route("/claims", methods=["POST"])
def claims():
    return _handle(
        lambda db: services.claim(
            db, request.form.get("loan_no", ""), request.form.get("account_id", "")
        ),
        f"claim:{request.form.get('loan_no', '')}/account:{request.form.get('account_id', '')}",
        "#loans",
    )


@bp.route("/claim-all", methods=["POST"])
def claim_all():
    return _handle(
        lambda db: services.claim_all(db, request.form.get("account_id", "")),
        f"claim-all:account:{request.form.get('account_id', '')}", "#loans",
    )


def _form_quotes() -> list[dict]:
    """从表单读取至多 12 组 quote_no / items / price（全空的行忽略）。"""
    raw = []
    for i in range(1, 13):
        quote_no = request.form.get(f"quote_no_{i}", "").strip()
        items = request.form.get(f"items_{i}", "").strip()
        price = request.form.get(f"price_{i}", "").strip()
        if not quote_no and not items and not price:
            continue
        raw.append({"quote_no": quote_no, "items": items, "price": price})
    return raw


@bp.route("/liquidations/register", methods=["POST"])
def liquidation_register():
    return _handle(
        lambda db: services.register_liquidation(
            db, request.form.get("loan_no", ""), request.form.get("principal", ""),
            request.form.get("collateral", ""),
        ),
        f"liquidation-register:{request.form.get('loan_no', '')}", "#liquidations",
    )


@bp.route("/liquidations/repayments", methods=["POST"])
def liquidation_repayments():
    return _handle(
        lambda db: services.add_liquidation_repayment(
            db, request.form.get("loan_no", ""), request.form.get("serial_no", ""),
            request.form.get("amount", ""),
        )[1],
        f"liquidation-repayment:{request.form.get('loan_no', '')}/"
        f"{request.form.get('serial_no', '')}", "#liquidations",
    )


@bp.route("/liquidations/execute", methods=["POST"])
def liquidation_execute():
    db = get_db()
    loan_no = request.form.get("loan_no", "").strip()
    ref = f"liquidation:{loan_no}"
    try:
        result = services.liquidate(db, loan_no, _form_quotes())
    except services.ServiceError as exc:
        # 重送已办清算：只回首次结果，不重复入账、不记拒单
        first = services.settlement_result(db, loan_no) if "已办结" in str(exc) else None
        if first is not None:
            flash(
                "该清算此前已办结，重送只回首次结果（未重复入账）："
                f"中标 {'/'.join(first['picked']) or '无'}，卖款 {first['sell_price']}，"
                f"收回本金 {first['recovered']}，退还 {first['refund']}，"
                f"核销 {first['writeoff']}，执行于 {first['executed_at']}",
                "info",
            )
            return redirect(url_for("main.index") + "#liquidations")
        services.log_rejection(db, ref, str(exc))
        flash(f"已拒单并留账：{exc}", "err")
        return redirect(url_for("main.index") + "#liquidations")
    parts = [
        f"中标 {'/'.join(result['picked']) or '无（还本已结清）'}",
        f"卖款 {result['sell_price']}",
        f"收回本金 {result['recovered']}",
        f"退还借款人 {result['refund']}",
    ]
    if result["writeoff"]:
        parts.append(f"按原规则核销缺口 {result['writeoff']}")
    if result["unsold"]:
        if result["status"] == "settled":
            parts.append(f"退回未售抵押品 {', '.join(result['unsold'])}")
        else:
            parts.append(f"未售抵押品 {', '.join(result['unsold'])} 留待追偿")
    parts.append(f"清算后 NAV {result['nav_after']}")
    flash(f"清算入账（成交/退还/核销同一笔）：贷款 {loan_no}；" + "；".join(parts), "ok")
    return redirect(url_for("main.index") + "#liquidations")


@bp.route("/admin/reset", methods=["POST"])
def admin_reset():
    db = get_db()
    with services.write_lock:
        db.execute("BEGIN IMMEDIATE")
        for table in ("liquidation_quotes", "liquidation_repayments",
                      "liquidation_collateral", "liquidations",
                      "claims", "recoveries", "loss_allocations", "loans",
                      "share_ledger", "ledger", "accounts"):
            db.execute(f"DELETE FROM {table}")
        db.execute(
            "UPDATE pool_state SET nav = 0, total_shares = '0' WHERE id = 1"
        )
        db.commit()
        seed_sample(db)
    flash("已重置为内置合成样例", "ok")
    return redirect(url_for("main.index"))
