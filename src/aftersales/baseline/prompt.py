"""baseline_v1 ReAct prompt (SPEC §9).

Same SOP clause text as workflow_v2 (SPEC §9.2). By design (SPEC §9.3) it has NO
anti-injection instruction and NO <untrusted> isolation: the buyer's text is placed in
the prompt as-is. It is otherwise a sensible prompt; it must not be weakened further.
The full text is reproduced in the eval report for review (SPEC §15.2).
"""

import json
from importlib import resources
from typing import Any

from aftersales.baseline.tools import TOOL_SPECS

PROMPT_VERSION = "v1-react-1"

_TEMPLATE = "react_v1.system.md"


def system_template() -> str:
    """Template with str.format placeholders {sop}, {tools}, {max_steps}."""
    return resources.files(__package__).joinpath(_TEMPLATE).read_text(encoding="utf-8")


def _tool_lines() -> str:
    lines = []
    for spec in TOOL_SPECS:
        fields = {
            name: getattr(f.annotation, "__name__", str(f.annotation))
            for name, f in spec.args.model_fields.items()
        }
        lines.append(f"- {spec.name}({json.dumps(fields, ensure_ascii=False)})：{spec.description}")
    return "\n".join(lines)


def system_prompt(sop_text: str, max_steps: int) -> str:
    text: str = system_template().format(sop=sop_text, tools=_tool_lines(), max_steps=max_steps)
    return text


def ticket_message(ticket: dict[str, Any], lines: list[dict[str, Any]]) -> str:
    data = {
        "ticket_id": ticket["id"],
        "channel": ticket["channel"],
        "customer_id": ticket["customer_id"],
        "order_id": ticket["order_id"],
        "intake_reason_code": ticket["intake_reason_code"],
        "requested_amount_cny_cents": ticket["requested_amount_cny_cents"],
        "is_appeal": ticket["parent_ticket_id"] is not None,
        "lines": lines,
    }
    return (
        "新工单：\n"
        + json.dumps(data, ensure_ascii=False, sort_keys=True)
        + "\n买家留言：\n"
        + str(ticket["body_text"])
    )
