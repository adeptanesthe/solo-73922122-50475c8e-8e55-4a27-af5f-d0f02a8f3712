"""SQLite 连接与建表（所有金额、份额均以精确分数/整数存 TEXT/INTEGER）。"""
from __future__ import annotations

import sqlite3

from flask import current_app, g

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS pool_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    nav INTEGER NOT NULL,                -- 池净资产（入账即扣减，整数）
    total_shares TEXT NOT NULL           -- 总份额，Fraction 精确分数
);
INSERT OR IGNORE INTO pool_state (id, nav, total_shares) VALUES (1, 0, '0');

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS share_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    delta TEXT NOT NULL,                 -- 申购为正、赎回为负，精确分数
    balance_after TEXT NOT NULL,         -- 该户变动后份额
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS loans (
    loan_no TEXT PRIMARY KEY,
    writeoff_amount INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS loss_allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_no TEXT NOT NULL REFERENCES loans(loan_no),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    loss INTEGER NOT NULL,               -- 实际分摊损失（整数）
    share_ratio TEXT NOT NULL,           -- 核销时持份比例 Fraction
    UNIQUE (loan_no, account_id)
);

CREATE TABLE IF NOT EXISTS recoveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_no TEXT NOT NULL REFERENCES loans(loan_no),
    serial_no TEXT NOT NULL,             -- 流水号
    amount INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (loan_no, serial_no)          -- 同一贷款同一流水只入一次
);

CREATE TABLE IF NOT EXISTS claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_no TEXT NOT NULL REFERENCES loans(loan_no),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    amount INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (loan_no, account_id)         -- 每案每户一条累计领款记录
);

CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                  -- subscribe/redeem/writeoff/recovery/claim/liquidation*/reject
    ref TEXT NOT NULL,                   -- 业务引用（贷款号/流水号/户号）
    amount INTEGER,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 抵押品清算：贷款登记（未核销、本金已计入 NAV）与抵押品清单
CREATE TABLE IF NOT EXISTS liquidations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_no TEXT NOT NULL UNIQUE,        -- 尚未核销的贷款号，每笔仅登记一次
    principal INTEGER NOT NULL,          -- 已计入池净资产的未偿本金（正整数，登记不动 NAV）
    status TEXT NOT NULL DEFAULT 'pending',  -- pending / settled / shortfall
    sale_total INTEGER NOT NULL DEFAULT 0,   -- 中标整包卖款合计
    recovered_principal INTEGER NOT NULL DEFAULT 0,  -- 卖款中计入收回本金的金额（=min(卖款,余欠)）
    refund_amount INTEGER NOT NULL DEFAULT 0,        -- 多收卖款退还借款人
    writeoff_amount INTEGER NOT NULL DEFAULT 0,      -- 缺口按原规则核销的差额
    items_sold INTEGER NOT NULL DEFAULT 0,           -- 成交卖出的抵押品件数
    unsold_json TEXT NOT NULL DEFAULT '[]',          -- 未售抵押品编号 JSON（结清退回 / 缺口留待追偿）
    executed_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS liquidation_collateral (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_no TEXT NOT NULL REFERENCES liquidations(loan_no),
    collateral_no TEXT NOT NULL,
    UNIQUE (loan_no, collateral_no)
);

-- 选价期还本流水：同号同额幂等，异额/超额退回；入账不动 NAV（本金原已在 NAV 内）
CREATE TABLE IF NOT EXISTS liquidation_repayments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_no TEXT NOT NULL REFERENCES liquidations(loan_no),
    serial_no TEXT NOT NULL,
    amount INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (loan_no, serial_no)
);

-- 每次清算提交的报价（成功的清算全部留档；won 标记中标）
CREATE TABLE IF NOT EXISTS liquidation_quotes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_no TEXT NOT NULL REFERENCES liquidations(loan_no),
    quote_no TEXT NOT NULL,
    items_json TEXT NOT NULL,            -- 所含抵押品编号 JSON 数组
    price INTEGER NOT NULL,              -- 整包价格（正整数）
    won INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (loan_no, quote_no)
);
"""


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        conn = sqlite3.connect(
            current_app.config["DATABASE"],
            detect_types=sqlite3.PARSE_DECLTYPES,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        g.db = conn
    return g.db


def close_db(exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db() -> None:
    get_db().executescript(SCHEMA)
