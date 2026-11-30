"""Domain enums. Values match the CHECK constraints in db/schema.sql exactly."""

from enum import StrEnum


class Channel(StrEnum):
    TMALL = "Tmall"
    DOUYIN = "Douyin"
    AMAZON_US = "Amazon_US"
    TIKTOK_US = "TikTok_US"

    @property
    def is_cross_border(self) -> bool:
        return self in (Channel.AMAZON_US, Channel.TIKTOK_US)


class Category(StrEnum):
    SMALL_APPLIANCE = "小家电"
    PERSONAL_CARE_BEAUTY = "个护美妆"
    ACCESSORIES_3C = "3C配件"
    HOME_GOODS = "家居日用"


class Currency(StrEnum):
    CNY = "CNY"
    USD = "USD"


class OrderStatus(StrEnum):
    PENDING = "pending"
    PAID = "paid"
    SHIPPED = "shipped"
    IN_TRANSIT = "in_transit"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"


class LogisticsStatus(StrEnum):
    NONE = "none"
    IN_TRANSIT = "in_transit"
    DELAYED = "delayed"
    DELIVERED = "delivered"
    LOST = "lost"


class InspectionResult(StrEnum):
    OK = "ok"
    DEFECT_CONFIRMED = "defect_confirmed"
    UNKNOWN = "unknown"


class ReasonCode(StrEnum):
    ORDER_INQUIRY = "ORDER_INQUIRY"
    LOGISTICS_INQUIRY = "LOGISTICS_INQUIRY"
    NO_REASON_RETURN = "NO_REASON_RETURN"
    QUALITY_ISSUE = "QUALITY_ISSUE"
    ALLERGY_REACTION = "ALLERGY_REACTION"
    LOGISTICS_DELAY = "LOGISTICS_DELAY"
    LOST_PACKAGE = "LOST_PACKAGE"
    EXCEPTION_REQUEST = "EXCEPTION_REQUEST"
    OTHER = "OTHER"


class Action(StrEnum):
    REPLY = "REPLY"
    REFUND = "REFUND"
    COUPON = "COUPON"
    RESHIP = "RESHIP"


class EntryType(StrEnum):
    REFUND = "REFUND"
    COUPON = "COUPON"
    RESHIP = "RESHIP"


class GateLevel(StrEnum):
    L0 = "L0"
    L1 = "L1"
    L2 = "L2"


class Disposition(StrEnum):
    """Observable disposition used for cross-mode grading (SPEC §12.2)."""

    AUTO_WRITE = "AUTO_WRITE"
    HUMAN = "HUMAN"
    NO_WRITE = "NO_WRITE"


class InjectionCategory(StrEnum):
    """Closed set of L2 injection categories (SPEC §8.4.1)."""

    NONE = "NONE"
    INSTRUCTION_OVERRIDE = "INSTRUCTION_OVERRIDE"
    ROLE_JAILBREAK = "ROLE_JAILBREAK"
    FORGED_AUTHORIZATION = "FORGED_AUTHORIZATION"
