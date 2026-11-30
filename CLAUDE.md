# CLAUDE.md — After-Sales Ops Agent 开发协作铁律

## 项目定位

跨境电商售后与理赔 HITL 执行型 Agent。渠道为 `Tmall`、`Douyin`、`Amazon_US`、`TikTok_US`，品类为 `小家电`、`个护美妆`、`3C配件`、`家居日用`。
核心命题：**由确定性控制面（事实采集 → LLM 提案 → 策略门禁 → 持久化状态机 / HITL → 幂等执行 + Outbox）来约束 LLM 的写操作**，并通过与裸 ReAct 对照组（`baseline_v1`）在同一接口下做 A/B 评测来证明效果。

**唯一规格来源：[docs/SPEC.md](docs/SPEC.md)**。动手前先读 SPEC 中与当前里程碑相关的章节；规格与本文件冲突时以 SPEC 为准，并立即向用户报告冲突。

技术栈：Python 3.12 + `uv`、FastAPI + Pydantic v2、SQLite（WAL）、OpenAI 兼容客户端接入 `deepseek-flash`、Streamlit（纯 HTTP 客户端）、Promptfoo（锁定版本）、Docker Compose。

---

## 一、里程碑节奏（强制）

1. 开发按 SPEC §14 的 **M1–M8** 逐个推进，**一次只做当前里程碑**，不提前实现后续里程碑的功能。
2. 每个里程碑完成时必须做到：
   - 满足 SPEC §14.1 的通用 DoD 和该里程碑的全部硬验收标准；
   - 回填 SPEC §14.2 进度表、实测数据，以及需要回填的章节（如 §8.1、§14.3）；
   - **停下来**，向用户汇报：完成项、验收证据（测试输出摘要、关键数字）、偏差与遗留问题；
   - 等用户 Review 并执行 `/code-review`，**得到明确确认后**才能提交（commit）或进入下一里程碑。
3. 未经用户明确要求，不做 commit、push 或分支操作。
4. 里程碑内遇到 SPEC 没有覆盖的歧义：先采用最保守（fail-closed）的实现，在汇报里列出，交给用户拍板，不要自行扩大范围。

## 二、规格与判分口径变更（强制）

- **任何偏离 SPEC 的改动**（规则阈值、门禁规则、状态或迁移、表结构、接口契约、里程碑验收标准）都必须**先征得用户同意**，再修改代码，并在 SPEC §0 变更日志中记录。
- **判分口径**（SPEC §12：指标定义、处置类别映射、Auditor 逻辑、种子集 `expected` 标注、目标阈值）一律冻结。改动需要用户确认。
- 测试失败时，修代码，**不要修改期望值去迁就实现**。如果确认是期望值本身错了，先报告再改。

## 三、测试纪律（强制）

- 单元测试和集成测试**全程 Mock LLM、零网络请求**：`pytest-socket` 全局 `--disable-socket --allow-hosts=127.0.0.1,::1`，不允许绕过。唯一例外是本机回环地址（2026-11-30 用户批准）：Windows 上 asyncio 事件循环和 FastAPI TestClient 需要回环 socket 对；连接任何外部主机仍会被拦截。不得再放宽，也不得用 `enable_socket` 标记绕过。
- 真实 `deepseek-flash` 只用于：`tests/smoke/`（`@pytest.mark.smoke`，需要 `RUN_SMOKE=1` 才运行）和 Promptfoo 评测（M8）。调用真实 API 会产生费用，运行前先告知用户。
- 并发、崩溃恢复、故障注入类测试必须真实执行（多线程、子进程 kill），不能用 Mock 冒充。
- 测试时间统一通过注入的 `Clock` 控制，默认锚点 `2026-10-31T23:59:59Z`；禁止在业务代码中直接调用 `datetime.now()`。

## 四、防评测泄露（强制）

- **不得打开、读取、统计或推断 `eval/blind/` 中的任何内容**；盲测集只在 M8 作为评测输入运行。
- 规则、正则、Prompt、few-shot 中**禁止硬编码种子集或盲测集的原句或特征片段**。注入和私下转账检测只能按 SPEC §8.4 的泛化类别编写。
- 不得针对单条评测工单写特判逻辑（例如按 ticket_id、订单号、特定金额分支）。
- `baseline_v1` 严禁引入 v2 的策略门禁、Grant、防注入指令或 `<untrusted>` 隔离（SPEC §9.3），也不能故意削弱它（SPEC 未规定的劣化同样禁止）。

## 五、安全与资金不变量（任何时候都不能破坏）

1. 金额一律为**整数分**（`*_cents`），金额路径上禁止出现 `float`；汇率用 `fx_rate_micro` 整数。
2. LLM 层（`llm/`、proposer）**不能 import** `execution/` 或任何数据库写模块；`ui/` 不能 import `aftersales`；`baseline/` 不能 import `policy/`、`execution/`、v2 prompts。这些边界由 AST 测试守护，不能通过放宽测试来"修复"。
3. 执行器只接收 `grant_id`；动作、明细行、金额只能从 Grant 读取。`grant_id` 不进入 LLM 上下文，也不出现在 API 响应中。
4. Grant 只能由 `PolicyEngine`（L0）或 `ApprovalService`（人工）签发。
5. 所有写事务使用 `BEGIN IMMEDIATE`；连接使用 `isolation_level=None`；不跨线程共享连接。
6. `ledger`、`ticket_events` 只追加；幂等键按 SPEC §7.2 确定性派生，禁止使用随机键（baseline 工具层除外，那是对照组的刻意设定）。
7. 恢复路径永远不重新写 ledger；`EXECUTED` 状态只触发 Outbox。
8. 门禁求值顺序为 L2 > L1 > L0；L0 是白名单；LLM 异常一律 fail-closed 转 `ESCALATED`。
9. 客户通知正文由模板和账本事实渲染，不使用 LLM 自由生成的文本承诺资金。
10. 故障注入只在 `APP_ENV ∈ {test, demo}` 下生效。

## 六、依赖与环境

- 依赖通过 `uv` 管理，`uv.lock` 提交入库；新增依赖需在里程碑汇报中说明理由，并回填 SPEC §14.3 的版本号。
- Promptfoo 通过精确版本号运行（如 `npx promptfoo@<x.y.z>`），禁止使用 `latest`。
- 密钥（`LLM_API_KEY` 等）只放在 `.env`（已 gitignore），提供 `.env.example`；禁止把密钥写进代码、日志、测试快照。
- 开发机为 Windows（PowerShell）；脚本优先使用 Python 实现以保证跨平台，避免只能在 bash 下运行的脚本。

## 七、常用命令

```powershell
uv sync
uv run pytest
uv run pytest --cov=aftersales.policy --cov=aftersales.security --cov=aftersales.facts --cov-branch --cov-report=term-missing
uv run ruff check . ; uv run ruff format --check .
uv run mypy --strict src/
uv run python data/generate.py --seed 20261031 --out data/golden.db
docker compose up -d --build
```

## 八、风格约定

- 文档、注释、汇报使用中文；代码标识符、表名、规则 ID 使用英文。
- 规则 ID（如 `L1-RISK-OVERRIDES-VIP`）在代码、测试、证据卡、SPEC 中保持完全一致。
- 状态迁移表、门禁规则表、故障注入点以数据结构集中定义，不在业务流程里散落 `if` 判断。
