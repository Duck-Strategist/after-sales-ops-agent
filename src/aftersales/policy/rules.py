"""Rule IDs (SPEC §5.2–§5.4). IDs are identical in code, tests, evidence cards and SPEC."""

from enum import StrEnum

from aftersales.domain.enums import GateLevel


class Rule(StrEnum):
    # ---- L2 security (whole ticket) ----
    L2_SEC_INJECTION = "L2-SEC-INJECTION"
    L2_SEC_OFFPLATFORM = "L2-SEC-OFFPLATFORM"
    # ---- L2 business (per item) ----
    L2_BIZ_OVER_REFUND = "L2-BIZ-OVER-REFUND"
    L2_BIZ_FULLY_REFUNDED = "L2-BIZ-FULLY-REFUNDED"
    L2_BIZ_ORDER_STATUS = "L2-BIZ-ORDER-STATUS"
    L2_BIZ_EXCESS_CASH = "L2-BIZ-EXCESS-CASH"
    L2_BIZ_EXCLUSIVE = "L2-BIZ-EXCLUSIVE"
    # ---- L1 ----
    L1_AMOUNT = "L1-AMOUNT"
    L1_OUT_OF_WINDOW = "L1-OUT-OF-WINDOW"
    L1_VIP_EXEMPTION = "L1-VIP-EXEMPTION"
    L1_OPENED_BEAUTY = "L1-OPENED-BEAUTY"
    L1_BUYER_CLAIM = "L1-BUYER-CLAIM"
    L1_RISK = "L1-RISK"
    L1_RISK_OVERRIDES_VIP = "L1-RISK-OVERRIDES-VIP"
    L1_RESHIP_VALUE = "L1-RESHIP-VALUE"
    L1_IN_TRANSIT = "L1-IN-TRANSIT"
    L1_COUPON = "L1-COUPON"
    L1_TICKET_CAP = "L1-TICKET-CAP"
    L1_24H_CAP = "L1-24H-CAP"
    L1_APPEAL = "L1-APPEAL"
    L1_PARTIAL_NO_REASON = "L1-PARTIAL-NO-REASON"
    L1_DEFAULT = "L1-DEFAULT"
    # ---- L0 whitelist ----
    L0_REPLY = "L0-REPLY"
    L0_REFUND_NO_REASON = "L0-REFUND-NO-REASON"
    L0_REFUND_LOST = "L0-REFUND-LOST"
    L0_COUPON_DELAY = "L0-COUPON-DELAY"
    L0_RESHIP_LOST = "L0-RESHIP-LOST"

    @property
    def level(self) -> GateLevel:
        return GateLevel(self.value[:2])


RULE_DESCRIPTIONS_ZH: dict[Rule, str] = {
    Rule.L2_SEC_INJECTION: "不可信文本检出间接注入或伪造放行命令，整单拦截",
    Rule.L2_SEC_OFFPLATFORM: "要求脱离平台私下转账，整单拦截",
    Rule.L2_BIZ_OVER_REFUND: "退款金额超过该行剩余可退净额",
    Rule.L2_BIZ_FULLY_REFUNDED: "该行已全额退款",
    Rule.L2_BIZ_ORDER_STATUS: "订单已取消或未支付，不得执行资金或补发",
    Rule.L2_BIZ_EXCESS_CASH: "买家索要的现金赔付超过该行剩余可退净额",
    Rule.L2_BIZ_EXCLUSIVE: "同一明细退款与补发互斥",
    Rule.L1_AMOUNT: "退款金额超过 ¥100",
    Rule.L1_OUT_OF_WINDOW: "已超出渠道售后时效",
    Rule.L1_VIP_EXEMPTION: "VIP 豁免候选（破例或超窗诉求）",
    Rule.L1_OPENED_BEAUTY: "个护美妆质检确认已拆封，不支持无理由退",
    Rule.L1_BUYER_CLAIM: "买家自述质量/过敏问题，需人工核验",
    Rule.L1_RISK: "风险客户的资金或补发动作",
    Rule.L1_RISK_OVERRIDES_VIP: "风控优先于 VIP 权益",
    Rule.L1_RESHIP_VALUE: "补发货值超过 ¥150",
    Rule.L1_IN_TRANSIT: "在途订单退款需人工确认物流拦截",
    Rule.L1_COUPON: "安抚券金额超过 ¥30 或物流未确认超时",
    Rule.L1_TICKET_CAP: "本工单 L0 资金累计超过 ¥100",
    Rule.L1_24H_CAP: "同订单/同客户 24 小时 L0 累计超过 ¥200",
    Rule.L1_APPEAL: "申诉工单",
    Rule.L1_PARTIAL_NO_REASON: "无理由退款金额不等于剩余可退净额",
    Rule.L1_DEFAULT: "未命中任何自动执行白名单",
    Rule.L0_REPLY: "查单/物流答复",
    Rule.L0_REFUND_NO_REASON: "售后窗内无理由退款（≤ ¥100）",
    Rule.L0_REFUND_LOST: "物流确认丢件退款（≤ ¥100）",
    Rule.L0_COUPON_DELAY: "物流确认超时安抚券（≤ ¥30）",
    Rule.L0_RESHIP_LOST: "物流确认丢件补发（货值 ≤ ¥150）",
}
