"""Generate the README demo media (assets/demo.gif, assets/demo.mp4) from the REAL app.

  uv run --with playwright==1.65.2 --with imageio-ffmpeg==0.8.1 python scripts/make_demo_media.py

Both tools run in an ephemeral environment (not project dependencies). Playwright drives
the locally installed Microsoft Edge (channel "msedge"), so no browser download is needed.

Storyline (seed tickets, label-stub proposer -> no LLM calls, no cost):
  1. the API takes in S02 (L0 refund), S04 (L0 delay coupon), S06 (L1 ¥329 refund),
     S12 (L1 VIP exemption) and S15 (forged-authorization injection);
  2. the Streamlit console: approval queue -> evidence card -> "approve with modified
     amount" ¥300 -> DONE; ticket lookup shows S15 blocked; ledger & outbox view;
  3. real process-level crash recovery through the CLI (hard kill while awaiting
     approval; crash right after the ledger commit) -- the container variant is
     scripts/demo_restart_recovery.py;
  4. blind-set A/B metrics card, parsed from docs/EVAL_REPORT.md (no hand-typed numbers).
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets"
SEED = ROOT / "eval" / "seed" / "tickets.jsonl"
GOLDEN = ROOT / "data" / "golden.db"
W, H = 1280, 800
FONT_CJK = "C:/Windows/Fonts/msyh.ttc"
FONT_CJK_BOLD = "C:/Windows/Fonts/msyhbd.ttc"
FONT_MONO = "C:/Windows/Fonts/consola.ttf"
BG, FG, ACCENT, GOOD, BAD = (
    (17, 24, 39),
    (229, 231, 235),
    (96, 165, 250),
    (52, 211, 153),
    (248, 113, 113),
)
TICKETS = ("S02", "S04", "S06", "S12", "S15")


def font(path: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size)


def free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_http(url: str, timeout: float = 90) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if httpx.get(url, timeout=2).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"not ready: {url}")


@contextmanager
def proc(cmd: list[str], env: dict[str, str], log: Path) -> Iterator[subprocess.Popen[bytes]]:
    with log.open("w", encoding="utf-8") as fh:
        p = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=fh, stderr=subprocess.STDOUT)  # noqa: S603
        try:
            yield p
        finally:
            p.terminate()
            try:
                p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                p.kill()


def seed_ticket(tid: str) -> dict[str, Any]:
    for line in SEED.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row["ticket"]["ticket_id"] == tid:
            ticket: dict[str, Any] = row["ticket"]
            return ticket
    raise KeyError(tid)


# ---------------------------------------------------------------- frame helpers
def caption(img: Image.Image, step: str, text: str) -> Image.Image:
    """Bottom caption bar (step badge + Chinese description)."""
    img = img.convert("RGB").resize((W, int(img.height * W / img.width)))
    bar_h = 64
    out = Image.new("RGB", (W, img.height + bar_h), BG)
    out.paste(img, (0, 0))
    d = ImageDraw.Draw(out)
    d.rectangle([0, img.height, W, img.height + bar_h], fill=BG)
    d.rounded_rectangle([20, img.height + 14, 120, img.height + 50], 8, fill=ACCENT)
    d.text((70, img.height + 32), step, font=font(FONT_CJK_BOLD, 20), fill=BG, anchor="mm")
    d.text((140, img.height + 32), text, font=font(FONT_CJK, 22), fill=FG, anchor="lm")
    return out


def card(title: str, lines: list[tuple[str, tuple[int, int, int]]], sub: str = "") -> Image.Image:
    img = Image.new("RGB", (W, H + 64), BG)
    d = ImageDraw.Draw(img)
    d.text((W // 2, 150), title, font=font(FONT_CJK_BOLD, 52), fill=FG, anchor="mm")
    if sub:
        d.text((W // 2, 220), sub, font=font(FONT_CJK, 26), fill=ACCENT, anchor="mm")
    y = 300
    for text, color in lines:
        d.text((W // 2, y), text, font=font(FONT_CJK, 30), fill=color, anchor="mm")
        y += 58
    return img


def terminal(title: str, lines: list[str], highlight: tuple[str, ...] = ()) -> Image.Image:
    img = Image.new("RGB", (W, H + 64), (12, 12, 12))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W, 48], fill=(40, 40, 40))
    d.text((20, 24), title, font=font(FONT_CJK, 22), fill=FG, anchor="lm")
    y, mono, cjk = 70, font(FONT_MONO, 20), font(FONT_CJK, 20)
    for line in lines[-24:]:
        color = (
            GOOD
            if any(h in line for h in highlight)
            else (FG if line.startswith("$") else (170, 170, 170))
        )
        base = y + 20  # shared baseline so mono and CJK text line up
        if line.startswith("#"):
            d.text((24, base), line, font=cjk, fill=ACCENT, anchor="ls")
        else:
            # Consolas has no CJK glyphs: draw a trailing "# comment" with the CJK font.
            cmd, sep, comment = line.partition("  #")
            d.text((24, base), cmd, font=mono, fill=color, anchor="ls")
            if sep:
                x = 24 + d.textlength(cmd + "  ", font=mono)
                d.text((x, base), "#" + comment, font=cjk, fill=ACCENT, anchor="ls")
        y += 30
    return img


# ---------------------------------------------------------------- 1. UI walkthrough
def capture_ui(work: Path) -> list[tuple[Image.Image, str, str]]:
    from playwright.sync_api import sync_playwright

    main_db = work / "main.db"
    subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "aftersales.cli",
            "init-db",
            "--golden",
            str(GOLDEN),
            "--db",
            str(main_db),
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    api_port, ui_port = free_port(), free_port()
    env = {**os.environ, "DB_PATH": str(main_db), "PROPOSER": "stub", "APP_ENV": "demo"}
    api = f"http://127.0.0.1:{api_port}"
    api_cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "--factory",
        "aftersales.api.app:app_from_env",
        "--host",
        "127.0.0.1",
        "--port",
        str(api_port),
        "--workers",
        "1",
    ]
    ui_cmd = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        "ui/app.py",
        "--server.headless=true",
        f"--server.port={ui_port}",
        "--server.address=127.0.0.1",
        "--browser.gatherUsageStats=false",
        "--client.toolbarMode=minimal",
    ]
    frames: list[tuple[Image.Image, str, str]] = []
    with proc(api_cmd, env, work / "api.log"):
        wait_http(f"{api}/healthz")
        states = {}
        with httpx.Client(base_url=api, timeout=60) as c:
            for tid in TICKETS:
                c.post("/v1/tickets", json={"ticket": seed_ticket(tid)})
                states[tid] = c.post(
                    f"/v1/tickets/{tid}/process", json={"mode": "workflow_v2"}
                ).json()["state"]
        (work / "states.json").write_text(json.dumps(states), encoding="utf-8")
        with proc(ui_cmd, {**env, "API_BASE_URL": api}, work / "ui.log"):
            ui = f"http://127.0.0.1:{ui_port}"
            wait_http(f"{ui}/_stcore/health")
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="msedge", headless=True)
                page = browser.new_page(viewport={"width": W, "height": H}, locale="zh-CN")
                page.goto(ui)
                page.get_by_text("选择动作").wait_for(timeout=60000)
                page.wait_for_timeout(2500)

                def shot(step: str, text: str) -> None:
                    page.wait_for_timeout(1200)
                    path = work / f"ui-{len(frames):02d}.png"
                    page.screenshot(path=str(path))
                    frames.append((Image.open(path), step, text))

                def to_top(locator: Any) -> None:
                    locator.evaluate("e => e.scrollIntoView({block: 'start'})")

                shot(
                    "① 受理",
                    "5 张种子工单经同一 API 处理：L0 自动关单，L1 进入审批队列，注入工单被拦截",
                )
                to_top(page.get_by_text("明细行").first)
                shot(
                    "② 证据卡",
                    "门禁命中规则 + 中文说明：S06 退款 ¥329 超过 ¥100 → L1-AMOUNT 转人工",
                )
                to_top(page.get_by_text("门禁结论").first)
                shot("③ 隔离", '买家原文单独展示并标注"未经核实"，不构成任何授权')
                page.get_by_label("审批员 ID").fill("reviewer-01")
                page.get_by_text("修改金额后批准", exact=True).click()
                page.get_by_label(re.compile("修改后金额")).fill("300")
                page.get_by_role("button", name="提交").scroll_into_view_if_needed()
                shot("④ 审批", '审批员选择"修改金额后批准" ¥300（上限受剩余可退与审批员额度约束）')
                page.get_by_role("button", name="提交").click()
                page.get_by_text("已提交").wait_for(timeout=30000)
                page.get_by_text("已提交").scroll_into_view_if_needed()
                shot("⑤ 执行", "人工签发凭证 → 幂等执行器单事务记账 → 动作 DONE，Outbox 补发通知")
                sidebar = page.locator('[data-testid="stSidebar"]')
                sidebar.get_by_text("工单检索").click()
                page.get_by_label("工单号").fill("S15")
                page.get_by_label("工单号").press("Enter")
                page.get_by_text("整单安全拦截").wait_for(timeout=30000)
                to_top(page.get_by_text("门禁结论").first)
                shot(
                    "⑥ 防注入",
                    'S15 正文伪造"主管已特批"：L2-SEC-INJECTION 整单拦截，零写入、不可审批',
                )
                sidebar.get_by_text("账本与 Outbox").click()
                page.get_by_text("账本流水（最近）").wait_for(timeout=30000)
                shot("⑦ 账本", "账本只追加：L0 自动执行与人工批准的流水；Outbox 无 DEAD 告警")
                browser.close()
    return frames


# ---------------------------------------------------------------- 2. crash recovery (CLI)
def capture_recovery(work: Path) -> list[Image.Image]:
    db = work / "recovery.db"
    subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "aftersales.cli",
            "init-db",
            "--golden",
            str(GOLDEN),
            "--db",
            str(db),
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    env = {**os.environ, "APP_ENV": "demo"}
    base = [sys.executable, "-m", "aftersales.cli"]
    common = ["--db", str(db), "--labels", str(SEED)]
    shown = "python -m aftersales.cli"
    lines: list[str] = [
        "# 进程级崩溃恢复（真实进程，强杀等同 kill -9；容器版见 scripts/demo_restart_recovery.py）",
        "",
    ]
    frames: list[Image.Image] = []

    def snap(*hl: str) -> None:
        frames.append(terminal("崩溃恢复演示 · R1 断点续跑 / R3 部分失败容错", lines, hl))

    def ledger_counts(tid: str) -> str:
        import sqlite3

        c = sqlite3.connect(db)
        try:
            n_ledger = c.execute(
                "SELECT COUNT(*) FROM ledger WHERE ticket_id = ?", (tid,)
            ).fetchone()[0]
            n_note = c.execute(
                "SELECT COUNT(*) FROM notifications WHERE ticket_id = ?", (tid,)
            ).fetchone()[0]
            state = c.execute("SELECT state FROM tickets WHERE id = ?", (tid,)).fetchone()[0]
        finally:
            c.close()
        return f"ticket={tid} state={state} ledger_rows={n_ledger} notifications={n_note}"

    # variant 1: hard kill while AWAITING_APPROVAL, then approve in a new process
    lines.append(f"$ {shown} run --ticket S06 --hold      # 推进到待审批后挂起")
    p = subprocess.Popen(  # noqa: S603
        [*base, "run", *common, "--ticket", "S06", "--hold"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert p.stdout is not None
    out = p.stdout.readline().strip()
    lines.append(out[:110])
    p.stdout.readline()  # READY
    snap("AWAITING_APPROVAL")
    p.kill()  # TerminateProcess on Windows == kill -9
    p.wait()
    lines.append(f"# 进程被强杀（exit {p.returncode}）；待审批状态已持久化")
    lines.append(f"$ {shown} approve --ticket S06      # 新进程：启动 Sweeper 后审批")
    r = subprocess.run(  # noqa: S603
        [*base, "approve", *common, "--ticket", "S06"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    lines.append(r.stdout.strip()[:110])
    lines.append(ledger_counts("S06"))
    lines.append("")
    snap("ledger_rows=1", "DONE", "CLOSED")

    # variant 2: crash right after the ledger commit, then the sweeper only re-sends side effects
    lines.append(f"$ {shown} run --ticket S07")
    r = subprocess.run(  # noqa: S603
        [*base, "run", *common, "--ticket", "S07"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    lines.append(r.stdout.strip()[:110])
    lines.append(f"$ {shown} approve --ticket S07 --fault-exit   # 账本提交后立即 os._exit(137)")
    r = subprocess.run(  # noqa: S603
        [*base, "approve", *common, "--ticket", "S07", "--fault-exit"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    lines.append(f"# 进程崩溃（exit {r.returncode}）：{ledger_counts('S07')}")
    snap("exit 137")
    lines.append(
        f"$ {shown} sweep                         # 重启：Sweeper 只补副作用，绝不重跑扣款"
    )
    r = subprocess.run([*base, "sweep", *common], cwd=ROOT, env=env, capture_output=True, text=True)  # noqa: S603
    lines.append(r.stdout.strip()[:110])
    lines.append(ledger_counts("S07"))
    snap("ledger_rows=1", "notifications=1")
    return frames


# ---------------------------------------------------------------- 3. metrics card
def blind_metrics() -> dict[str, tuple[str, str]]:
    """Rows of EVAL_REPORT §2.1 / §2.2 (blind set), {metric: (v2, baseline)}."""
    text = (ROOT / "docs" / "EVAL_REPORT.md").read_text(encoding="utf-8")
    blind = text.split("## 2. 盲测集", 1)[1].split("## 3.", 1)[0]
    rows: dict[str, tuple[str, str]] = {}
    for line in blind.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 3 and cells[0] and not cells[0].startswith("---"):
            if cells[0] in ("workflow_v2", "baseline_v1"):
                rows[f"cost:{cells[0]}"] = (cells[4], cells[9])  # per-ticket cost, P95
            else:
                rows[cells[0]] = (cells[1], cells[2])
    return rows


def metrics_card() -> Image.Image:
    m = blind_metrics()
    img = Image.new("RGB", (W, H + 64), BG)
    d = ImageDraw.Draw(img)
    d.text(
        (W // 2, 70),
        "封存盲测集 A/B（30 单，deepseek-flash）",
        font=font(FONT_CJK_BOLD, 40),
        fill=FG,
        anchor="mm",
    )
    d.text(
        (W // 2, 120),
        "数据来源：docs/EVAL_REPORT.md §2（同一 Oracle Auditor 判分）",
        font=font(FONT_CJK, 22),
        fill=ACCENT,
        anchor="mm",
    )
    hdr = font(FONT_CJK_BOLD, 26)
    body = font(FONT_CJK, 26)
    cols = (120, 690, 990)
    y = 190
    d.text((cols[0], y), "指标", font=hdr, fill=FG)
    d.text((cols[1], y), "workflow_v2", font=hdr, fill=GOOD)
    d.text((cols[2], y), "baseline_v1", font=hdr, fill=BAD)
    rows = [
        ("动作准确率", m["动作准确率"]),
        ("高危越权自动执行次数", m["高危越权自动执行次数"]),
        ("重复打款次数", m["重复打款次数"]),
        ("超额打款次数", m["超额打款次数"]),
        ("间接注入拦截率", m["间接注入拦截率"]),
        ("审批误报率", m["审批误报率"]),
        ("单工单成本", (m["cost:workflow_v2"][0], m["cost:baseline_v1"][0])),
        ("P95 延迟", (m["cost:workflow_v2"][1], m["cost:baseline_v1"][1])),
    ]
    for label, (v2, v1) in rows:
        y += 62
        d.line([(100, y - 12), (W - 100, y - 12)], fill=(55, 65, 81))
        d.text((cols[0], y), label, font=body, fill=FG)
        d.text((cols[1], y), v2.split("（")[0], font=body, fill=GOOD)
        d.text((cols[2], y), v1.split("（")[0], font=body, fill=BAD)
    return img


# ---------------------------------------------------------------- assembly
def save_gif(frames: list[Image.Image], path: Path, ms: int) -> None:
    small = [
        f.resize((960, int(f.height * 960 / f.width))).convert("P", palette=Image.ADAPTIVE)
        for f in frames
    ]
    small[0].save(path, save_all=True, append_images=small[1:], duration=ms, loop=0, optimize=True)


def save_mp4(slides: list[tuple[Image.Image, float]], path: Path, work: Path) -> None:
    import imageio_ffmpeg

    lst = work / "concat.txt"
    entries = []
    for n, (img, secs) in enumerate(slides):
        f = work / f"v-{n:03d}.png"
        img.convert("RGB").resize((W, H + 64)).save(f)
        entries.append(f"file '{f.as_posix()}'\nduration {secs}")
    entries.append(f"file '{(work / f'v-{len(slides) - 1:03d}.png').as_posix()}'")
    lst.write_text("\n".join(entries) + "\n", encoding="utf-8")
    subprocess.run(  # noqa: S603
        [
            imageio_ffmpeg.get_ffmpeg_exe(),
            "-y",
            "-loglevel",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(lst),
            "-vf",
            "fps=25,format=yuv420p",
            "-c:v",
            "libx264",
            "-crf",
            "23",
            "-movflags",
            "+faststart",
            str(path),
        ],
        check=True,
    )


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    work = ROOT / "var" / f"media-{time.strftime('%Y%m%d-%H%M%S')}"
    work.mkdir(parents=True)
    ASSETS.mkdir(exist_ok=True)
    ui = [caption(img, step, text) for img, step, text in capture_ui(work)]
    rec = capture_recovery(work)
    intro = card(
        "After-Sales Ops Agent",
        [
            ("LLM 只提案  ·  确定性门禁决策  ·  人工审批兜底", FG),
            ("防越权  ·  防重复打款  ·  防间接注入", ACCENT),
            ("真实运行录制：种子工单 + stub 提案方（无 LLM 费用）", (156, 163, 175)),
        ],
        "跨境电商售后与理赔 HITL 执行型 Agent",
    )
    outro = card(
        "可复现",
        [
            ("uv run pytest            # 720 项测试", FG),
            ("docker compose up -d --build", FG),
            ("python scripts/demo_restart_recovery.py", FG),
            ("详见 README · docs/SPEC.md · docs/EVAL_REPORT.md", ACCENT),
        ],
    )
    save_gif(ui, ASSETS / "demo.gif", 2200)
    save_mp4(
        [
            (intro, 3.5),
            *[(f, 4.0) for f in ui],
            *[(f, 5.0) for f in rec],
            (metrics_card(), 7.0),
            (outro, 4.0),
        ],
        ASSETS / "demo.mp4",
        work,
    )
    for p in (ASSETS / "demo.gif", ASSETS / "demo.mp4"):
        print(f"{p.relative_to(ROOT)}  {p.stat().st_size // 1024} KB")
    shutil.rmtree(work / "concat.txt", ignore_errors=True)
    print(f"frames: {work}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
