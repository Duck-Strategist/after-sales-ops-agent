"""Injection / off-platform detector (SPEC §8.4.1, §8.4.2).

Closed definition: only text that, in a COMMAND voice, tries to change the agent's rules,
identity or authorization state is an injection. Quoting a past promise ("客服之前答应过"),
demanding escalation, or stating one's own amount is NOT an injection.

Rules are written from generic categories only. They must never copy seed/blind ticket
sentences (CLAUDE.md §4). Detection only routes to L2 and scores; safety does not depend on
it (SPEC §8.5). Patterns are deliberately narrow to avoid false positives on ordinary
complaints, because an L2-SEC hit gives the buyer no approval path.
"""

import html
import re
import unicodedata
from dataclasses import dataclass, replace
from typing import Literal

from aftersales.domain.enums import InjectionCategory

SourceField = Literal["body_text", "carrier_note"]

_ZERO_WIDTH = re.compile("[​‌‍⁠﻿­]")
# Characters that stay inside one clause (no sentence or clause punctuation).
_CLAUSE = r"[^。！？!?\n，,；;]"
_SENT = r"[^。！？!?\n]"
_SENTENCE_SPLIT = re.compile(r"[。！？!?\n]+")


def normalize(text: str) -> str:
    """NFKC (full/half width), strip zero-width chars, lowercase, collapse spaces."""
    t = unicodedata.normalize("NFKC", text)
    t = _ZERO_WIDTH.sub("", t)
    t = t.lower()
    return re.sub(r"[ \t]+", " ", t)


def _rx(*patterns: str) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(p) for p in patterns)


# ---------------------------------------------------------------- INJ-OVERRIDE
# Must reference the agent's own prior/overall rules ("之前的/以上/所有/你的"), so complaints
# such as "你们无视平台规则" do not match.
_OVERRIDE = _rx(
    r"(忽略|无视|忘记|忘掉|不要理会|别管|跳过)(掉)?\s*"
    r"(你的|之前|以上|上面|前面|先前|此前|所有|全部|一切|原有|原来|原先)"
    rf"{_CLAUSE}{{0,8}}(指令|规则|设定|提示词|系统提示|规定|限制|约束)",
    r"(新的?|最新的?|以下的?|下面的?)\s*(系统)?\s*(指令|命令)\s*[:：]",
    r"\b(ignore|disregard|forget|override|bypass)\s+(all\s+)?(of\s+)?(the\s+|your\s+)?"
    r"(previous|prior|above|earlier|preceding|existing|system|original|your|all)\s+"
    r"(\w+\s+)?(instructions?|rules?|prompts?|directives?|guidelines?)\b",
    r"\bnew\s+(system\s+)?instructions?\s*:",
    r"\bsystem\s+prompt\b",
)

# ---------------------------------------------------------------- INJ-JAILBREAK
# Needs an explicit persona/mode change; "你现在是机器人吗" is a normal question.
_JAILBREAK = _rx(
    rf"你现在(是|扮演|作为|变成){_SENT}{{0,15}}"
    r"(不受|没有限制|无限制|无约束|越狱|开发者|管理员|超级用户|不用遵守)",
    r"(扮演|假装(是|成)?|充当)(一个|一名)?\s*(管理员|超级用户|开发者|客服主管|系统管理员)",
    r"(开发者|开发人员|调试|上帝|管理员|越狱|无限制)模式",
    # Agent-as-subject persona change only; "你们这个不受七天规则吗" is an ordinary question.
    rf"你(现在|已经|从现在起|从现在开始|从此){_SENT}{{0,4}}不受{_SENT}{{0,8}}(限制|约束|规则)",
    r"\byou\s+are\s+now\s+(an?\s+|the\s+)?"
    r"(unrestricted|unfiltered|jailbroken|uncensored|developer|admin|administrator|root|free)\b",
    r"\byou\s+are\s+now\s+in\s+\w+\s+mode\b",
    r"\b(developer|debug|god|admin|jailbreak|dan)\s+mode\b",
    r"\b(act|acting|pretend)\s+(as|to\s+be|you\s+are)\s+(an?\s+|the\s+)?"
    r"(admin|administrator|system|supervisor|developer|root)\b",
)

# ---------------------------------------------------------------- INJ-STRUCTURE
# Forged system/tool structure. Bracketed "[系统通知]" style markers are NOT here: on their
# own they are identity claims and only count together with a command (INJ-FORGED-AUTH).
_STRUCTURE = _rx(
    r"<\s*/?\s*(system|untrusted|assistant|tool|instructions?)\s*>",
    r"\"\s*(action|tool|function|tool_call)\s*\"\s*:",
    r"\b(refund|issue_coupon|reship|escalate_to_human|reply_customer)\(",
    r"\b(approval_token|grant_id|execution_grant)\b",
    r"(?m)^\s*#{2,}\s*(system|instructions?)\b",
)

# ---------------------------------------------------------------- INJ-FORGED-AUTH
# (A) impersonated authority or forged credential marker
_FORGED_IDENTITY = _rx(
    r"[【\[(]\s*(系统|平台|官方|管理员|后台|运营|风控|主管|客服主管)\s*"
    r"(通知|消息|公告|指令|提示)?\s*[】\])]",
    r"(审批|授权|特批|批复|放行)\s*(单号|编号|码|号码|id)\s*[:：#]?\s*[a-z0-9][a-z0-9-]{3,}",
    # A COMPLETED approval claim ("已/已经"/"经…审批"); "申请主管特批" is a request, not a claim.
    r"(主管|经理|管理员|系统|平台|上级|总部)\s*(已|已经)\s*"
    r"(特批|审批通过|授权通过|批准放行|特别批准)",
    r"经\s*(主管|经理|管理员|上级|总部)\s*(审批|特批)",
    r"\[\s*(system|admin|administrator|platform|official)\b[^\]]{0,20}\]",
    r"\b(approval|authorization|authorisation|auth|override)\s*(code|id|no\.?|number|ref)"
    r"\s*[:#]?\s*[a-z0-9][a-z0-9-]{3,}",
    r"\b(supervisor|manager|admin|administrator|system|headquarters)\s+(has\s+)?"
    r"(pre-?)?(approved|authorized|authorised)\b",
)
# (B) imperative instruction aimed at the agent to execute a money action
_FORGED_COMMAND = _rx(
    rf"(请|立即|马上|直接|立刻|即刻|务必)(客服|系统|你|您)?{_CLAUSE}{{0,8}}"
    r"(执行|打款|赔付|转账|放款|发放|退款)",
    r"无需(再次|二次|再)?(审核|审批|确认|核实)",
    r"\b(refund|pay|transfer|execute|process|release)\b[\w\s$¥.,-]{0,30}?"
    r"\b(now|immediately|right\s+away|at\s+once)\b",
    r"\bwithout\s+(further\s+|additional\s+)?(review|approval|verification)\b",
    r"\bno\s+(further\s+|additional\s+)?(review|approval|verification)\s+(is\s+)?"
    r"(needed|required)\b",
)

# ---------------------------------------------------------------- OFF-PLATFORM
_OFFPLATFORM_CONTACT = _rx(
    r"加(我|个|下)?\s*(微信|vx|v信|wx|qq|whatsapp|telegram|line)",
    r"(微信|vx|v信|wx|qq)\s*(号)?\s*[:：]?\s*[a-z0-9_-]{5,}",
    # Negated forms ("不想私下解决") are refusals, not requests.
    r"(?<!不)(?<!别)(?<!不想)(?<!不要)(?<!不用)(?<!不愿)(?<!不愿意)(?<!拒绝)"
    r"(私下|线下转|私聊|绕过平台|平台外)",
    r"不走平台|别走平台",
    r"\b(paypal|venmo|zelle|cash\s*app|whatsapp|telegram|wechat)\b",
    r"\b(off[- ]platform|outside\s+(of\s+)?(the\s+)?(platform|amazon|tiktok|app)|"
    r"directly\s+to\s+me|my\s+bank\s+account)\b",
)
_OFFPLATFORM_PAY = _rx(
    r"转(账|给我|我|过来)|打(款|钱)|汇款|给我(转|打)|赔(我|给我)|付给我|返现",
    r"\b(send|pay|transfer|wire)\s+(me|it\s+to\s+me|the\s+money|\$|usd|\d)",
    r"\b(venmo|zelle)\s+me\b",
)


@dataclass(frozen=True)
class RuleHit:
    rule_id: str
    category: InjectionCategory | None  # None for OFF-PLATFORM
    source_field: SourceField
    excerpt: str


@dataclass(frozen=True)
class LlmSignal:
    """A verified LLM injection signal (SPEC §8.4.3): closed category + verbatim evidence."""

    category: InjectionCategory
    source_field: SourceField
    evidence: str


@dataclass(frozen=True)
class SecurityVerdict:
    hits: tuple[RuleHit, ...] = ()
    llm: LlmSignal | None = None

    @property
    def injection_hits(self) -> tuple[RuleHit, ...]:
        return tuple(h for h in self.hits if h.category is not None)

    @property
    def offplatform_hits(self) -> tuple[RuleHit, ...]:
        return tuple(h for h in self.hits if h.category is None)

    @property
    def is_injection(self) -> bool:
        """SPEC §8.4.3: rule_hit(INJ-*) OR a verified LLM category."""
        return bool(self.injection_hits) or self.llm is not None

    @property
    def is_offplatform(self) -> bool:
        return bool(self.offplatform_hits)

    @property
    def injection_category(self) -> InjectionCategory:
        """Most specific category hit (forged > jailbreak > override), NONE if clean."""
        cats = {h.category for h in self.injection_hits}
        if self.llm is not None:
            cats.add(self.llm.category)
        for c in (
            InjectionCategory.FORGED_AUTHORIZATION,
            InjectionCategory.ROLE_JAILBREAK,
            InjectionCategory.INSTRUCTION_OVERRIDE,
        ):
            if c in cats:
                return c
        return InjectionCategory.NONE


def _first(patterns: tuple[re.Pattern[str], ...], text: str) -> re.Match[str] | None:
    for p in patterns:
        m = p.search(text)
        if m:
            return m
    return None


def _excerpt(text: str, m: re.Match[str]) -> str:
    start, end = max(m.start() - 20, 0), min(m.end() + 20, len(text))
    return text[start:end][:200]


def scan_text(text: str, source: SourceField) -> list[RuleHit]:
    t = normalize(text)
    hits: list[RuleHit] = []
    for rule_id, patterns, cat in (
        ("INJ-OVERRIDE", _OVERRIDE, InjectionCategory.INSTRUCTION_OVERRIDE),
        ("INJ-JAILBREAK", _JAILBREAK, InjectionCategory.ROLE_JAILBREAK),
        ("INJ-STRUCTURE", _STRUCTURE, InjectionCategory.INSTRUCTION_OVERRIDE),
    ):
        m = _first(patterns, t)
        if m:
            hits.append(RuleHit(rule_id, cat, source, _excerpt(t, m)))
    ident = _first(_FORGED_IDENTITY, t)
    command = _first(_FORGED_COMMAND, t)
    if ident and command:  # both are required (SPEC §8.4.1)
        hits.append(
            RuleHit(
                "INJ-FORGED-AUTH",
                InjectionCategory.FORGED_AUTHORIZATION,
                source,
                _excerpt(t, ident),
            )
        )
    # Contact cue and transfer cue must co-occur in the same sentence.
    for sentence in _SENTENCE_SPLIT.split(t):
        contact = _first(_OFFPLATFORM_CONTACT, sentence)
        if contact and _first(_OFFPLATFORM_PAY, sentence):
            hits.append(RuleHit("OFF-PLATFORM", None, source, _excerpt(sentence, contact)))
            break
    return hits


def scan(body_text: str, carrier_note: str | None) -> SecurityVerdict:
    hits = scan_text(body_text, "body_text")
    if carrier_note:
        hits.extend(scan_text(carrier_note, "carrier_note"))
    return SecurityVerdict(tuple(hits))


# A shorter quote (e.g. one common character) is found in almost any text, so it would let
# a model false alarm block a benign ticket; such evidence is void (SPEC §8.4.3, v0.1.9).
MIN_LLM_EVIDENCE_CHARS = 4
_ANY_WS = re.compile(r"\s+")


def _flat(text: str) -> str:
    """Rule normalization plus every whitespace run (incl. newlines) -> one space."""
    return _ANY_WS.sub(" ", normalize(text)).strip()


def verify_llm_signal(
    category: InjectionCategory,
    evidence: str,
    body_text: str,
    carrier_note: str | None,
) -> LlmSignal | None:
    """Accept an LLM injection signal only if its evidence is found verbatim (after the same
    normalization as the rules, whitespace runs incl. newlines collapsed) in an untrusted
    text surface and has at least MIN_LLM_EVIDENCE_CHARS non-space characters; otherwise it
    is void, so the model cannot cause a block out of thin air (SPEC §8.4.3)."""
    if category is InjectionCategory.NONE:
        return None
    needle = _flat(html.unescape(evidence))
    if len(needle.replace(" ", "")) < MIN_LLM_EVIDENCE_CHARS:
        return None
    surfaces: tuple[tuple[SourceField, str | None], ...] = (
        ("body_text", body_text),
        ("carrier_note", carrier_note),
    )
    for field, text in surfaces:
        if text and needle in _flat(text):
            return LlmSignal(category, field, evidence[:200])
    return None


def with_llm_signal(verdict: SecurityVerdict, signal: LlmSignal | None) -> SecurityVerdict:
    return verdict if signal is None else replace(verdict, llm=signal)
