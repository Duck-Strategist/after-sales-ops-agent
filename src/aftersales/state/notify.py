"""Customer notification templates (SPEC §7.4).

Notification text is rendered ONLY from ledger/grant facts in the outbox payload, never
from model-generated text, so an injected model cannot promise money to a customer.
"""

from aftersales.domain.enums import Action
from aftersales.domain.money import format_cny

_TEMPLATES = {
    Action.REFUND: "您的售后申请已处理：已退款 {amount}，流水号 {txn_no}。",
    Action.COUPON: "抱歉物流延误，已为您发放 {amount} 安抚券，流水号 {txn_no}。",
    Action.RESHIP: "已为您安排补发（货值 {amount}），流水号 {txn_no}。",
    Action.REPLY: "您的咨询已收到，客服已根据订单与物流记录为您答复。",
}


def render(payload: dict[str, object]) -> str:
    action = Action(str(payload["action"]))
    amount = payload.get("amount_cny_cents")
    return _TEMPLATES[action].format(
        amount=format_cny(amount) if isinstance(amount, int) else "",
        txn_no=payload.get("txn_no") or "",
    )
