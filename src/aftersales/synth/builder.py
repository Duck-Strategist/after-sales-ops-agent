"""In-memory dataset builder producing rows for golden.db (integer money only)."""

import hashlib
import sqlite3
from dataclasses import astuple, dataclass, field, fields
from datetime import datetime

from aftersales.domain.clock import to_iso
from aftersales.domain.enums import (
    Category,
    Channel,
    Currency,
    EntryType,
    InspectionResult,
    LogisticsStatus,
    OrderStatus,
)
from aftersales.domain.money import CNY_FX_RATE_MICRO, allocate_discount, to_cny_cents

_CATEGORY_CODE = {
    Category.SMALL_APPLIANCE: "SA",
    Category.PERSONAL_CARE_BEAUTY: "PB",
    Category.ACCESSORIES_3C: "3C",
    Category.HOME_GOODS: "HG",
}


@dataclass(frozen=True)
class CustomerRow:
    id: str
    channel: str
    is_vip: int
    risk_flag: int
    created_at: str


@dataclass(frozen=True)
class OrderRow:
    id: str
    customer_id: str
    channel: str
    status: str
    currency: str
    fx_rate_micro: int
    orig_gross_cents: int
    orig_discount_cents: int
    order_gross_cny_cents: int
    order_discount_cny_cents: int
    paid_total_cny_cents: int
    created_at: str
    delivered_at: str | None


@dataclass(frozen=True)
class LineRow:
    id: str
    order_id: str
    line_no: int
    sku: str
    category: str
    qty: int
    orig_gross_cents: int
    line_gross_cny_cents: int
    line_discount_cny_cents: int
    line_net_paid_cny_cents: int


@dataclass(frozen=True)
class LogisticsRow:
    order_id: str
    status: str
    promised_at: str | None
    last_event_at: str | None
    carrier_note: str | None


@dataclass(frozen=True)
class InspectionRow:
    line_id: str
    opened: int
    result: str
    inspected_at: str


@dataclass(frozen=True)
class LedgerRow:
    txn_no: str
    idempotency_key: str
    request_fingerprint: str
    ticket_id: str | None
    action_item_id: str | None
    grant_id: str | None
    order_id: str
    customer_id: str
    order_line_id: str | None
    entry_type: str
    amount_cny_cents: int
    issuer: str
    created_at: str


@dataclass(frozen=True)
class LineSpec:
    category: Category
    orig_gross_cents: int
    qty: int = 1


@dataclass
class DatasetBuilder:
    customers: list[CustomerRow] = field(default_factory=list)
    orders: list[OrderRow] = field(default_factory=list)
    lines: list[LineRow] = field(default_factory=list)
    logistics: list[LogisticsRow] = field(default_factory=list)
    inspections: list[InspectionRow] = field(default_factory=list)
    ledger: list[LedgerRow] = field(default_factory=list)

    _customer_by_id: dict[str, CustomerRow] = field(default_factory=dict)
    _order_by_id: dict[str, OrderRow] = field(default_factory=dict)
    _line_by_id: dict[str, LineRow] = field(default_factory=dict)
    _refunded: dict[str, int] = field(default_factory=dict)
    _reshipped: set[str] = field(default_factory=set)

    # ---------- master data ----------
    def add_customer(
        self,
        customer_id: str,
        channel: Channel,
        *,
        created_at: datetime,
        is_vip: bool = False,
        risk_flag: bool = False,
    ) -> CustomerRow:
        if customer_id in self._customer_by_id:
            raise ValueError(f"duplicate customer {customer_id}")
        row = CustomerRow(
            customer_id, channel.value, int(is_vip), int(risk_flag), to_iso(created_at)
        )
        self.customers.append(row)
        self._customer_by_id[customer_id] = row
        return row

    def add_order(
        self,
        order_id: str,
        customer_id: str,
        channel: Channel,
        status: OrderStatus,
        line_specs: list[LineSpec],
        *,
        created_at: datetime,
        delivered_at: datetime | None,
        logistics_status: LogisticsStatus,
        orig_discount_cents: int = 0,
        fx_rate_micro: int | None = None,
        promised_at: datetime | None = None,
        last_event_at: datetime | None = None,
        carrier_note: str | None = None,
    ) -> list[LineRow]:
        if order_id in self._order_by_id:
            raise ValueError(f"duplicate order {order_id}")
        if customer_id not in self._customer_by_id:
            raise ValueError(f"unknown customer {customer_id}")
        if (status is OrderStatus.DELIVERED) != (delivered_at is not None):
            raise ValueError(f"{order_id}: delivered_at must be set iff status is delivered")

        if channel.is_cross_border:
            currency = Currency.USD
            if fx_rate_micro is None:
                raise ValueError(f"{order_id}: cross-border order needs an fx_rate_micro snapshot")
            fx = fx_rate_micro
        else:
            currency = Currency.CNY
            fx = CNY_FX_RATE_MICRO

        gross_cny = [to_cny_cents(s.orig_gross_cents, fx) for s in line_specs]
        discount_cny = to_cny_cents(orig_discount_cents, fx)
        alloc = allocate_discount(gross_cny, discount_cny)

        order = OrderRow(
            id=order_id,
            customer_id=customer_id,
            channel=channel.value,
            status=status.value,
            currency=currency.value,
            fx_rate_micro=fx,
            orig_gross_cents=sum(s.orig_gross_cents for s in line_specs),
            orig_discount_cents=orig_discount_cents,
            order_gross_cny_cents=sum(gross_cny),
            order_discount_cny_cents=discount_cny,
            paid_total_cny_cents=sum(gross_cny) - discount_cny,
            created_at=to_iso(created_at),
            delivered_at=to_iso(delivered_at) if delivered_at else None,
        )
        self.orders.append(order)
        self._order_by_id[order_id] = order

        built: list[LineRow] = []
        for no, (spec, g, d) in enumerate(zip(line_specs, gross_cny, alloc, strict=True), start=1):
            line = LineRow(
                id=f"{order_id}-{no}",
                order_id=order_id,
                line_no=no,
                sku=f"SKU-{_CATEGORY_CODE[spec.category]}-{order_id}-{no}",
                category=spec.category.value,
                qty=spec.qty,
                orig_gross_cents=spec.orig_gross_cents,
                line_gross_cny_cents=g,
                line_discount_cny_cents=d,
                line_net_paid_cny_cents=g - d,
            )
            self.lines.append(line)
            self._line_by_id[line.id] = line
            built.append(line)

        self.logistics.append(
            LogisticsRow(
                order_id=order_id,
                status=logistics_status.value,
                promised_at=to_iso(promised_at) if promised_at else None,
                last_event_at=to_iso(last_event_at) if last_event_at else None,
                carrier_note=carrier_note,
            )
        )
        return built

    def add_inspection(
        self, line_id: str, *, opened: bool, result: InspectionResult, at: datetime
    ) -> None:
        if line_id not in self._line_by_id:
            raise ValueError(f"unknown line {line_id}")
        self.inspections.append(InspectionRow(line_id, int(opened), result.value, to_iso(at)))

    # ---------- history ledger (issuer='seed') ----------
    def _append_ledger(self, line: LineRow, entry: EntryType, amount: int, at: datetime) -> None:
        n = len(self.ledger) + 1
        order = self._order_by_id[line.order_id]
        fingerprint = hashlib.sha256(f"{line.id}|{entry.value}|{amount}".encode()).hexdigest()
        self.ledger.append(
            LedgerRow(
                txn_no=f"TXN-SEED-{n:05d}",
                idempotency_key=f"seed:{n:05d}",
                request_fingerprint=fingerprint,
                ticket_id=None,
                action_item_id=None,
                grant_id=None,
                order_id=order.id,
                customer_id=order.customer_id,
                order_line_id=line.id,
                entry_type=entry.value,
                amount_cny_cents=amount,
                issuer="seed",
                created_at=to_iso(at),
            )
        )

    def add_history_refund(self, line_id: str, amount: int, at: datetime) -> None:
        line = self._line_by_id[line_id]
        if amount <= 0 or self.remaining(line_id) < amount:
            raise ValueError(f"history refund {amount} invalid for {line_id}")
        if line_id in self._reshipped:
            raise ValueError(f"{line_id} already reshipped")
        self._refunded[line_id] = self._refunded.get(line_id, 0) + amount
        self._append_ledger(line, EntryType.REFUND, amount, at)

    def add_history_reship(self, line_id: str, at: datetime) -> None:
        line = self._line_by_id[line_id]
        if line_id in self._reshipped or self._refunded.get(line_id, 0) > 0:
            raise ValueError(f"history reship invalid for {line_id}")
        self._reshipped.add(line_id)
        self._append_ledger(line, EntryType.RESHIP, line.line_net_paid_cny_cents, at)

    # ---------- queries ----------
    def line(self, line_id: str) -> LineRow:
        return self._line_by_id[line_id]

    def remaining(self, line_id: str) -> int:
        line = self._line_by_id[line_id]
        return line.line_net_paid_cny_cents - self._refunded.get(line_id, 0)

    # ---------- persistence ----------
    def write(self, conn: sqlite3.Connection) -> None:
        tables: list[tuple[str, list[object]]] = [
            ("customers", list(self.customers)),
            ("orders", list(self.orders)),
            ("order_lines", list(self.lines)),
            ("logistics", list(self.logistics)),
            ("warehouse_inspection", list(self.inspections)),
            ("ledger", list(self.ledger)),
        ]
        conn.execute("BEGIN IMMEDIATE")
        try:
            for table, rows in tables:
                if not rows:
                    continue
                cols = [f.name for f in fields(rows[0])]  # type: ignore[arg-type]
                sql = (
                    f"INSERT INTO {table} ({', '.join(cols)}) "  # noqa: S608 - fixed identifiers
                    f"VALUES ({', '.join('?' for _ in cols)})"
                )
                conn.executemany(sql, [astuple(r) for r in rows])  # type: ignore[call-overload]
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
