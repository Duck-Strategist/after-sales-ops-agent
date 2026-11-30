"""Random-but-deterministic background data (customers/orders/history) for realism.

Uses only integer randomness (randrange/randint/choice) so the no-float rule holds.
Background entities are fully separate from labeled scenarios (C-B*/O-B* ids).
"""

import random
from datetime import datetime, timedelta

from aftersales.domain.enums import (
    Category,
    Channel,
    InspectionResult,
    LogisticsStatus,
    OrderStatus,
)
from aftersales.synth.builder import DatasetBuilder, LineSpec

_H = timedelta(hours=1)
_FX_CHOICES = (7_100_000, 7_150_000, 7_200_000, 7_250_000, 7_300_000)
_STATUS_POOL = (
    [OrderStatus.DELIVERED] * 12
    + [OrderStatus.IN_TRANSIT] * 3
    + [OrderStatus.SHIPPED, OrderStatus.PAID, OrderStatus.CANCELLED, OrderStatus.PENDING]
)
_TRANSIT_LOGISTICS = (
    [LogisticsStatus.IN_TRANSIT] * 6 + [LogisticsStatus.DELAYED] * 2 + [LogisticsStatus.LOST]
)


def populate_background(
    b: DatasetBuilder, rng: random.Random, now: datetime, *, n_customers: int = 40
) -> None:
    channels = list(Channel)
    categories = list(Category)
    order_seq = 0
    for ci in range(1, n_customers + 1):
        cid = f"C-B{ci:03d}"
        channel = rng.choice(channels)
        b.add_customer(
            cid,
            channel,
            created_at=now - rng.randint(60, 900) * 24 * _H,
            is_vip=rng.randrange(100) < 15,
            risk_flag=rng.randrange(100) < 5,
        )
        for _ in range(rng.randint(1, 3)):
            order_seq += 1
            oid = f"O-B{order_seq:04d}"
            n_lines = rng.randint(1, 3)
            if channel.is_cross_border:
                specs = [
                    LineSpec(rng.choice(categories), rng.randrange(599, 9999))
                    for _ in range(n_lines)
                ]
                fx: int | None = rng.choice(_FX_CHOICES)
            else:
                specs = [
                    LineSpec(rng.choice(categories), rng.randrange(990, 59900))
                    for _ in range(n_lines)
                ]
                fx = None
            orig_total = sum(s.orig_gross_cents for s in specs)
            discount = rng.randrange(0, orig_total // 5) if rng.randrange(100) < 40 else 0

            status = rng.choice(_STATUS_POOL)
            delivered_at = None
            promised_at = None
            if status is OrderStatus.DELIVERED:
                delivered_at = now - rng.randint(2, 1200) * _H
                logistics = LogisticsStatus.DELIVERED
            elif status is OrderStatus.IN_TRANSIT:
                logistics = rng.choice(_TRANSIT_LOGISTICS)
                # promised_at must agree with the logistics status (checked by assertions):
                # in_transit -> promise still in the future; delayed/lost -> promise has passed.
                if logistics is LogisticsStatus.IN_TRANSIT:
                    promised_at = now + rng.randint(1, 72) * _H
                else:
                    promised_at = now - rng.randint(1, 120) * _H
            elif status is OrderStatus.SHIPPED:
                logistics = LogisticsStatus.IN_TRANSIT
                promised_at = now + rng.randint(24, 120) * _H
            else:
                logistics = LogisticsStatus.NONE
            created_at = (delivered_at or now) - rng.randint(72, 240) * _H

            lines = b.add_order(
                oid,
                cid,
                channel,
                status,
                specs,
                created_at=created_at,
                delivered_at=delivered_at,
                logistics_status=logistics,
                orig_discount_cents=discount,
                fx_rate_micro=fx,
                promised_at=promised_at,
                last_event_at=delivered_at or created_at + 24 * _H,
            )

            for line in lines:
                net = line.line_net_paid_cny_cents
                if delivered_at is not None:
                    if rng.randrange(100) < 30:
                        b.add_inspection(
                            line.id,
                            opened=rng.randrange(100) < 50,
                            result=rng.choice(list(InspectionResult)),
                            at=delivered_at + rng.randint(24, 96) * _H,
                        )
                    if net > 0 and rng.randrange(100) < 20:
                        hours_since = int((now - delivered_at) // _H)
                        amount = net if rng.randrange(100) < 60 else rng.randint(1, net)
                        b.add_history_refund(
                            line.id, amount, now - rng.randint(0, max(hours_since - 1, 0)) * _H
                        )
                elif logistics is LogisticsStatus.LOST and rng.randrange(100) < 30:
                    b.add_history_reship(line.id, now - rng.randint(1, 48) * _H)
