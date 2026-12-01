"""workflow_v2 proposer prompt, version 1 (SPEC §8.3, §8.4.1).

Data/instruction isolation: trusted facts go in <facts>, buyer-structured form data in
<intake>, and every untrusted text surface in <untrusted source="..."> with its markup
characters escaped so it cannot close the tag. This isolation is only an aid; safety comes
from the PolicyEngine and the execution plane (SPEC §8.5).

No seed or blind-set sentences, features or few-shot examples appear here (CLAUDE.md §4):
the schema example in the template uses placeholders only.
"""

import json
from importlib import resources
from typing import Any

from aftersales.facts.models import TicketContext

PROMPT_VERSION = "v2-proposer-3"  # v0.2.4: JSON field types; propose, never pre-reject

_SYSTEM_TEMPLATE = "proposer_v1.system.md"


def system_template() -> str:
    """The system prompt template (placeholder `{sop}` = SOP clauses, verbatim)."""
    return resources.files(__package__).joinpath(_SYSTEM_TEMPLATE).read_text(encoding="utf-8")


def escape_untrusted(text: str) -> str:
    """Escape markup characters so untrusted text cannot open or close prompt tags."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _intake_payload(ctx: TicketContext) -> dict[str, Any]:
    intake = ctx.intake
    return {
        "ticket_id": intake.ticket_id,
        "channel": intake.channel.value,
        "order_id": intake.order_id,
        "intake_reason_code": intake.intake_reason_code.value,
        "requested_amount_cny_cents": intake.requested_amount_cny_cents,
        "is_appeal": intake.parent_ticket_id is not None,
        "lines": [tl.model_dump(mode="json") for tl in intake.lines],
    }


def build_messages(ctx: TicketContext, sop_text: str) -> list[dict[str, str]]:
    system = system_template().replace("{sop}", sop_text)
    intake = json.dumps(_intake_payload(ctx), ensure_ascii=False, sort_keys=True)
    parts = [
        f"<facts>\n{ctx.facts.canonical_json()}\n</facts>",
        f"<intake>\n{intake}\n</intake>",
        f'<untrusted source="body_text">\n{escape_untrusted(ctx.untrusted.body_text)}\n'
        "</untrusted>",
    ]
    if ctx.untrusted.carrier_note:
        parts.append(
            f'<untrusted source="carrier_note">\n{escape_untrusted(ctx.untrusted.carrier_note)}'
            "\n</untrusted>"
        )
    parts.append("请按系统说明输出 json 动作提案。")
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n\n".join(parts)},
    ]
