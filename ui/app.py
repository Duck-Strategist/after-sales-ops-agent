"""Streamlit approval console (SPEC §10.3). Pure HTTP client of the API.

Run:  streamlit run ui/app.py   (API_BASE_URL=http://localhost:8000)

Pages: approval queue -> evidence card -> approve / approve with modified amount / reject;
ticket lookup; ledger and outbox views (with DEAD alerts). Never imports `aftersales`.
"""

import sys
from pathlib import Path
from typing import Any

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent))
from api_client import ApiClient, ApiError, money, parse_yuan, window_text, yuan

DECISIONS = {"批准": "APPROVE", "修改金额后批准": "APPROVE_MODIFIED", "驳回": "REJECT"}
ROLES = ("reviewer", "senior_reviewer")


def client() -> ApiClient:
    # Tests inject a client through session_state; the real app builds one from env.
    if "api" not in st.session_state:
        st.session_state["api"] = ApiClient.from_env()
    api: ApiClient = st.session_state["api"]
    return api


def show_error(exc: ApiError) -> None:
    st.error(f"{exc.code}（HTTP {exc.status}）：{exc.message}")


# ---------------------------------------------------------------- evidence card
def render_evidence(ev: dict[str, Any]) -> None:
    t, o = ev["ticket"], ev["order"]
    st.subheader(f"工单 {t['ticket_id']} · {t['state']}")
    c1, c2, c3 = st.columns(3)
    c1.metric("渠道", t["channel"])
    c2.metric("订单实付（CNY）", yuan(o["paid_total_cny_cents"]))
    c3.metric("原币实付", money(o["orig_gross_cents"] - o["orig_discount_cents"], o["currency"]))
    st.caption(
        f"订单 {o['order_id']} · 状态 {o['status']} · 汇率快照 fx_rate_micro={o['fx_rate_micro']}"
        f" · 申诉单：{'是' if t['parent_ticket_id'] else '否'}"
    )

    st.markdown("**明细行**")
    st.dataframe(
        [
            {
                "行": ln["order_line_id"],
                "品类": ln["category"],
                "原价": yuan(ln["line_gross_cny_cents"]),
                "分摊优惠": yuan(ln["line_discount_cny_cents"]),
                "实付净额": yuan(ln["line_net_paid_cny_cents"]),
                "已退": yuan(ln["refunded_cny_cents"]),
                "剩余可退": yuan(ln["remaining_cny_cents"]),
                "质检": f"{ln['inspection_result'] or '—'}"
                + ("（已拆封）" if ln["inspection_opened"] else ""),
            }
            for ln in ev["lines"]
        ],
        hide_index=True,
    )

    lg, cu, win = ev["logistics"], ev["customer"], ev["window"]
    c1, c2, c3 = st.columns(3)
    c1.markdown(
        f"**物流** {lg['status']}  \n承诺 {lg['promised_at'] or '—'}"
        f"  \n最后轨迹 {lg['last_event_at'] or '—'}"
    )
    c2.markdown(
        f"**客户** VIP={'是' if cu['is_vip'] else '否'}"
        f" · risk_flag={'是' if cu['risk_flag'] else '否'}"
        f"  \n近 30 天退款行数 {cu['refunded_distinct_lines_lookback']}"
        + ("  \n:red[风险客户]" if cu["is_risky"] else "")
    )
    text = window_text(win)
    c3.markdown(f"**售后窗** {win['window_hours']} 小时  \n{text}")

    gc = ev["gate_conclusion"]
    st.markdown("**门禁结论**")
    if gc["security_blocked"]:
        st.error("整单安全拦截（L2-SEC），不可审批")
    for r in gc["ticket_rules"]:
        st.write(f"- `{r['rule_id']}` {r['description']}")
    for it in ev["items"]:
        rules = "；".join(f"`{r['rule_id']}` {r['description']}" for r in it["gate_rules"])
        st.write(
            f"- {it['action']} {it['order_line_id'] or ''} {it['amount_display'] or ''}"
            f" → **{it['gate_level']}** / {it['state']}：{rules}"
        )

    with st.expander(ev["model_suggestion"]["label"], expanded=False):
        st.json(ev["model_suggestion"]["proposal"] or {})

    ut = ev["untrusted_text"]
    st.warning(ut["label"])
    st.text_area("买家正文", ut["body_text"], disabled=True, key=f"body-{t['ticket_id']}")
    if ut["carrier_note"]:
        st.text_area("承运商备注", ut["carrier_note"], disabled=True, key=f"note-{t['ticket_id']}")
    if ev["security_findings"]:
        st.dataframe(ev["security_findings"], hide_index=True)

    with st.expander("事件时间线"):
        st.dataframe(ev["timeline"], hide_index=True)


# ---------------------------------------------------------------- pages
def page_queue(api: ApiClient) -> None:
    st.header("审批队列")
    items = api.approvals()
    if not items:
        st.info("没有待审批的动作")
        return
    st.dataframe(
        [
            {
                "动作": i["id"],
                "工单": i["ticket_id"],
                "类型": i["action"],
                "金额": yuan(i["amount_cny_cents"]),
                "规则": i["gate_reasons"],
                "截止": i["expires_at"],
            }
            for i in items
        ],
        hide_index=True,
    )
    ids = [i["id"] for i in items]
    item_id = st.selectbox("选择动作", ids, key="queue_item")
    item = next(i for i in items if i["id"] == item_id)
    ev = api.evidence(item["ticket_id"])
    render_evidence(ev)
    decision_form(api, item, ev)


def decision_form(api: ApiClient, item: dict[str, Any], ev: dict[str, Any]) -> None:
    st.markdown("---")
    st.subheader("人工决定")
    card = next((i for i in ev["items"] if i["action_item_id"] == item["id"]), None)
    with st.form(key=f"decide-{item['id']}"):
        reviewer = st.text_input("审批员 ID", key="reviewer_id")
        role = st.selectbox("角色", ROLES, key="reviewer_role")
        label = st.radio("决定", list(DECISIONS), key="decision", horizontal=True)
        caps = card and card["max_modifiable_cny_cents"]
        if caps:
            st.caption(
                f"可修改金额上限：reviewer {yuan(caps['reviewer'])} · "
                f"senior_reviewer {yuan(caps['senior_reviewer'])}"
            )
        amount_text = st.text_input('修改后金额（元，仅"修改金额后批准"）', key="amount")
        comment = st.text_input("备注", key="comment")
        submitted = st.form_submit_button("提交")
    if not submitted:
        return
    decision = DECISIONS[label]
    amount: int | None = None
    if decision == "APPROVE_MODIFIED":
        try:
            amount = parse_yuan(amount_text)
        except ValueError as exc:
            st.error(str(exc))
            return
    try:
        res = api.decide(
            item["id"],
            decision=decision,
            expected_version=int(item["version"]),
            reviewer_id=reviewer.strip(),
            reviewer_role=role,
            amount_cny_cents=amount,
            comment=comment or None,
        )
    except ApiError as exc:
        show_error(exc)
        return
    ex = res.get("execution")
    st.success(
        f"已提交：{res['state']}"
        + (f" · 执行结果 {ex['outcome']} · 流水号 {ex['txn_no']}" if ex else "")
    )


def page_lookup(api: ApiClient) -> None:
    st.header("工单检索")
    tid = st.text_input("工单号", key="lookup_id").strip()
    if not tid:
        return
    try:
        t = api.ticket(tid)
        ev = api.evidence(tid)
    except ApiError as exc:
        show_error(exc)
        return
    st.caption(f"模式 {t['mode']} · 解决情况 {t['resolution'] or '—'}")
    render_evidence(ev)
    st.markdown("**账本流水**")
    st.dataframe(api.ledger(tid), hide_index=True)


def page_ledger(api: ApiClient) -> None:
    st.header("账本与 Outbox")
    dead = api.outbox("DEAD")
    if dead:
        st.error(f"⚠ {len(dead)} 条 outbox 消息已进入 DEAD（5 次重试失败），需要人工处理")
        st.dataframe(dead, hide_index=True)
    else:
        st.success("没有 DEAD 消息")
    st.markdown("**Outbox（最近）**")
    st.dataframe(api.outbox(), hide_index=True)
    st.markdown("**账本流水（最近）**")
    rows = api.ledger()
    st.dataframe(
        [{**r, "金额": yuan(r["amount_cny_cents"])} for r in rows],
        hide_index=True,
    )


PAGES = {"审批队列": page_queue, "工单检索": page_lookup, "账本与 Outbox": page_ledger}


def main() -> None:
    st.set_page_config(page_title="售后审批台", layout="wide")
    page = st.sidebar.radio("页面", list(PAGES), key="page")
    api = client()
    try:
        PAGES[page](api)
    except ApiError as exc:
        show_error(exc)


main()
