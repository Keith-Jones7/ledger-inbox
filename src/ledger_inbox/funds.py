"""Confirmed local trades and an exact, per-currency view of confirmed movements."""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

from iso4217 import Currency

from .domain import valid_timestamp

INVESTMENT = re.compile(
    r"理财|申购|赎回|朝朝宝|朝朝盈|贵金属|积存金|银证转账|证券|成交编号|定期存款|基金定投|ETF|\b(?:brokerage|securities|mutual fund)\b",
    re.IGNORECASE,
)

TRADE_FIELDS = (
    "instrument",
    "side",
    "quantity",
    "unit_price",
    "execution_id",
    "fee_minor",
)


def suspicious(entry) -> bool:
    return (
        entry.transaction_type == "investment"
        or entry.trade is not None
        or any(
            INVESTMENT.search(value or "")
            for value in (entry.merchant, entry.category, entry.note, entry.account)
        )
    )


def _positive(value: object) -> Decimal:
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"(?:0|[1-9]\d{0,8})(?:\.\d{1,6})?", value, re.ASCII)
        or Decimal(value) <= 0
    ):
        raise ValueError("数量和单价需为正数，最多 9 位整数、6 位小数")
    return Decimal(value)


def _identifier(value: object, field: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9._\-\u4e00-\u9fff]{1,64}", value.strip()
    ):
        raise ValueError(f"请填写{field}，不要使用空格或账户号码")
    return value.strip().upper()


def validate_trade(payload: dict) -> dict:
    """A user attests one actual fill. An order or an aggregate isn't a fill."""
    if (
        payload.get("executed") is not True
        or payload.get("transaction_type") != "investment"
    ):
        raise ValueError("请核对单笔实际成交，委托或多笔汇总不能入账")
    if payload.get("currency") != "CNY":
        raise ValueError("只支持人民币成交")
    at = payload.get("occurred_at")
    if not valid_timestamp(at) or not re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+08:00", at
    ):
        raise ValueError("请填写精确到秒的北京时间")
    account = _identifier(payload.get("account"), "账本别名")
    trade = payload.get("trade")
    if not isinstance(trade, dict) or set(trade) != set(TRADE_FIELDS):
        raise ValueError("成交字段不完整")
    symbol = trade["instrument"]
    if not isinstance(symbol, str) or not re.fullmatch(
        r"(?:[15][0-9]{5}|GOLD_G)", symbol
    ):
        raise ValueError("请填境内 ETF 六位代码（1 或 5 开头）或 GOLD_G")
    qty, price = _positive(trade["quantity"]), _positive(trade["unit_price"])
    if symbol != "GOLD_G" and qty != qty.to_integral_value():
        raise ValueError("ETF 份数必须是整数")
    amount = payload.get("amount_minor")
    if (
        type(amount) is not int
        or not 0 < amount <= 2**53 - 1
        or int((qty * price * 100).to_integral_value(rounding=ROUND_HALF_UP)) != amount
    ):
        raise ValueError("请核对成交金额，应等于单价乘数量，不含手续费")
    fee = trade["fee_minor"]
    if fee is not None and (type(fee) is not int or not 0 <= fee < amount):
        raise ValueError("手续费必须非负且小于成交金额")
    if trade["side"] not in ("buy", "sell"):
        raise ValueError("请选择买入或卖出")
    return {
        "transaction_type": "investment",
        "currency": "CNY",
        "amount_minor": amount,
        "occurred_at": at,
        "account": account,
        "trade": {
            **trade,
            "execution_id": _identifier(trade["execution_id"], "成交编号"),
            "quantity": format(qty.normalize(), "f"),
            "unit_price": format(price.normalize(), "f"),
        },
    }


def reject_duplicate(
    connection: sqlite3.Connection, tenant_id: str, entry: dict
) -> None:
    """Check inside the same immediate transaction that records the receipt."""
    trade = entry["trade"]
    for row in connection.execute(
        """SELECT r.entry_json FROM ingest_events e
            JOIN recognition_results r ON r.event_id=e.id
            WHERE e.tenant_id=? AND e.status='trade_recorded'""",
        (tenant_id,),
    ):
        previous = json.loads(row[0])
        if (
            previous["account"] != entry["account"]
            or previous["occurred_at"][:10] != entry["occurred_at"][:10]
        ):
            continue
        prior = previous["trade"]
        if prior["execution_id"] == trade["execution_id"]:
            raise ValueError("该账本当天已有相同成交编号，请勿重复记账")
        if (trade["instrument"], trade["side"]) != (prior["instrument"], prior["side"]):
            continue
        if (
            previous["occurred_at"] == entry["occurred_at"]
            and previous["amount_minor"] == entry["amount_minor"]
            and prior["quantity"] == trade["quantity"]
        ):
            raise ValueError("同一秒已有相同成交，请核对编号，避免重复")


def money(amount: int, currency: str) -> str:
    digits = Currency(currency).exponent
    return f"{Decimal(amount).scaleb(-digits):.{digits}f}"


def snapshot(
    connection: sqlite3.Connection,
    tenant_id: str,
    month: str | None = None,
    *,
    all_rows: bool = False,
) -> dict:
    """Movement, never balances. Pending, ambiguous and unconfirmed writes are excluded."""
    totals = defaultdict(
        lambda: dict(income=0, expense=0, refund=0, trade_cash=0, unknown_fees=0)
    )
    changes = defaultdict(Decimal)
    recent = []
    for row in connection.execute(
        """SELECT e.id,e.status,r.entry_json FROM ingest_events e
       JOIN recognition_results r ON r.event_id=e.id
       LEFT JOIN delivery_operations d ON d.event_id=e.id
       WHERE e.tenant_id=? AND (e.status='trade_recorded' OR
          (e.status='completed' AND d.state='confirmed'))
       ORDER BY e.updated_at DESC,e.id""",
        (tenant_id,),
    ):
        data = json.loads(row["entry_json"])
        if month:
            if not data.get("occurred_at"):
                continue
            when = datetime.fromisoformat(data["occurred_at"].replace("Z", "+00:00"))
            if when.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m") != month:
                continue
        code = data["currency"]
        amount = data["amount_minor"]
        kind = data["transaction_type"]
        record = {
            "id": row["id"],
            "occurred_at": data.get("occurred_at"),
            "currency": code,
            "amount": money(amount, code),
            "kind": kind,
        }
        if row["status"] == "trade_recorded":
            trade = data["trade"]
            sign = 1 if trade["side"] == "buy" else -1
            fee = trade["fee_minor"]
            totals[code]["trade_cash"] -= sign * amount + (fee or 0)
            totals[code]["unknown_fees"] += int(fee is None)
            changes[(data["account"], trade["instrument"])] += sign * Decimal(
                trade["quantity"]
            )
            record.update(
                kind=trade["side"],
                account=data["account"],
                **{k: trade[k] for k in ("instrument", "quantity", "unit_price")},
                fee=None if fee is None else money(fee, code),
            )
        else:
            if kind in ("expense", "income", "refund"):
                totals[code][kind] += amount
            record.update(merchant=data.get("merchant"), category=data.get("category"))
        if all_rows or len(recent) < 30:
            recent.append(record)
    return {
        "totals": [
            {
                "currency": code,
                "unknown_fees": items["unknown_fees"],
                "daily_net": money(
                    items["income"] + items["refund"] - items["expense"], code
                ),
                **{
                    k: money(items[k], code)
                    for k in ("expense", "income", "refund", "trade_cash")
                },
            }
            for code, items in sorted(totals.items())
        ],
        "positions": [
            dict(
                account=key[0],
                instrument=key[1],
                quantity=format(value.normalize(), "f"),
            )
            for key, value in sorted(changes.items())
        ],
        "recent": recent,
    }


def export_csv(records: list[dict]) -> bytes:
    """Export only the projected fields, never raw recognition or image references."""
    buf = io.StringIO(newline="")
    fields = (
        "occurred_at",
        "kind",
        "currency",
        "amount",
        "merchant",
        "category",
        "account",
        "instrument",
        "quantity",
        "unit_price",
        "fee",
    )
    writer = csv.writer(buf, quoting=csv.QUOTE_ALL)
    writer.writerow(fields)

    def cell(value):
        if not isinstance(value, str):
            return value
        clean = " ".join(value.split())
        return (
            "'" + clean
            if clean.startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))
            else clean
        )

    for row in records:
        writer.writerow(cell(row.get(k)) for k in fields)
    return buf.getvalue().encode("utf-8-sig")
