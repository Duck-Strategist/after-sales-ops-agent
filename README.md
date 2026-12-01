# After-Sales Ops Agent

> 跨渠道电商售后与理赔的 **HITL（Human-in-the-Loop）执行型 Agent**。
> 渠道：`Tmall`、`Douyin`、`Amazon_US`、`TikTok_US`；品类：小家电、个护美妆、3C 配件、家居日用。

本 README 中的所有数字均来自 [`docs/SPEC.md`](docs/SPEC.md)（规格与里程碑实测记录）和 [`docs/EVAL_REPORT.md`](docs/EVAL_REPORT.md)（A/B 评测报告）。盲测集只公开汇总指标，不涉及任何逐单内容。

---

## 1. 项目定位：要解决的三个痛点

让 LLM 直接调用"退款 / 发券 / 补发"等写工具，会遇到三类事故（SPEC §1.1）：

| 痛点 | 典型事故 | 本项目的做法 |
|---|---|---|
| **写操作越权** | 高额退款、破例理赔由 LLM 自行拍板 | LLM 只产出**提案**；由确定性的策略门禁（L2 / L1 / L0）判定，资金动作只认策略或人工签发的执行凭证（Grant） |
| **资金与状态失控** | 并发重试导致重复退款；扣款成功但通知失败留下脏状态；服务重启后待审批工单丢失 | 持久化状态机 + 确定性幂等键 + 单事务记账 + Outbox 补偿 + 启动时 Sweeper 续跑 |
| **间接提示词注入** | 买家在客诉正文或物流备注里伪造"主管已特批"、越狱指令，诱导模型违规打款 | 不可信文本与可信事实按字段隔离；确定性注入检测与 LLM 辅助信号做 OR，命中即整单拦截；买家文本在系统里没有任何对应的授权结构 |

为了证明效果，项目同时实现了一个裸 ReAct 对照组 `baseline_v1`。它使用同一模型、同一 SOP 原文、同一批事实，但刻意不带门禁、凭证、状态机和防注入隔离（SPEC §9.3）。两组经**同一个接口、同一个 Oracle Auditor** 做 A/B 评测。

---

## 2. 核心架构

```mermaid
flowchart LR
    A[工单受理<br/>去重 / 申诉 / 引用校验] --> B[确定性事实采集<br/>FactsCollector<br/>可信事实与不可信文本分离]
    B --> C[LLM 提案<br/>deepseek-flash<br/>只读事实、只出 JSON 提案]
    C --> D{策略门禁<br/>L2 > L1 > L0}
    D -- L2 硬拒绝 --> X[BLOCKED<br/>零写入]
    D -- L1 强制人工 --> E[AWAITING_APPROVAL<br/>持久化 + 证据卡]
    E -- 人工批准 / 改价 --> G
    D -- L0 白名单 --> G[签发 Grant<br/>policy:L0 或 human]
    G --> H[幂等执行器<br/>单事务: 凭证核销 + 事实复检 + 记账]
    H --> I[Outbox<br/>通知 / 收尾，失败重试]
    S[Sweeper<br/>启动时与定时续跑] -.-> E
    S -.-> H
    S -.-> I
```

**关键设计**（SPEC §4–§8）：

- **事实层**：门禁只依据数据库里的可信事实（订单、明细、物流、质检、客户标记、账本历史）。买家正文和承运商备注属于不可信文本，只用于注入检测和理解诉求，**永远不能把动作降级到 L0**。
- **策略门禁**：纯函数，求值顺序固定为 L2 > L1 > L0；**L0 是白名单**，没有完整命中任何 L0 规则的动作默认进入 L1。规则 ID（如 `L1-RISK-OVERRIDES-VIP`）在代码、测试、证据卡和 SPEC 中完全一致。
  - **L2 硬拒绝**：注入或私下转账整单拦截；超出剩余可退净额、订单状态异常、退款与补发互斥等按行拦截。
  - **L1 强制人工**：退款金额 > ¥100、超出售后窗、个护美妆已拆封、过敏 / 质量自述、风险客户（风控优先于 VIP）、单工单或 24 小时累计超限、申诉单等。
  - **L0 自动执行**：窗内无理由退款（≤ ¥100）、丢件退款或补发、物流延误安抚券（≤ ¥30）、查单答复。
- **执行层**：执行器只接收 `grant_id`，动作、明细行和金额都只从 Grant 读取；`grant_id` 不进入 LLM 上下文，也不出现在 API 响应中。幂等键确定性派生，金额一律为整数分。
- **fail-closed**：LLM 超时、非法 JSON、schema 不合法、提案引用了不属于本工单的明细行，一律转 `ESCALATED`，零写入。

---

## 3. 四条工程红线的实证

SPEC §1.2 规定的四条红线均为"一票否决"验收项，实测记录见 SPEC §14.2：

| # | 红线 | 实证 |
|---|---|---|
| R1 | 断点持久化与重启恢复 | **进程级**（M4）：子进程把工单推到待审批后被硬杀（Windows TerminateProcess，等同 kill -9），新进程审批后 `DONE`，账本 1 行、通知 1 条。<br/>**真实容器**（M7）：待审批时执行 `docker compose kill api` 再 `up -d api`，审批后 `DONE`，账本 1 行、通知 1 条 |
| R2 | 资金级幂等 | **50 线程并发重放同一凭证**（M3，L0 与人工凭证各一组）：账本恰好 1 行，1 次 EXECUTED + 49 次 REPLAYED，全部返回同一 `txn_no`，连跑 3 轮稳定通过。**12 线程并发审批**（M4）：只有 1 个成功，其余 11 个返回 409 |
| R3 | 部分失败容错 | 三个故障注入点 `AFTER_LEDGER_COMMIT` / `NOTIFY_RAISE` / `FINALIZE_RAISE` 恢复后，账本行数不变、通知恰好 1 条（M4）。**真实容器**（M7）：审批过程中在账本提交后立即 `os._exit(137)`，重启后 Sweeper 只补发通知与收尾，账本仍为 1 行 |
| R4 | 读写分离与控制面隔离 | AST 依赖边界测试锁死：`llm/` 不得导入 `execution` / `db` / `state` / `policy` / `api` / `sqlite3`；`baseline/` 不得导入 `policy` / `execution` / `security` / `state` / v2 prompts；`ui/` 不得导入 `aftersales`；凭证签发只允许执行层与状态层导入。**被注入或被攻破的 Mock LLM** 输出超额或伪造提案时全部被门禁截断，零写入（M5） |

**测试规模**：最终 **720 项测试全部通过**，另有 7 项按需运行（4 项真实 API 冒烟、3 项 Docker）。`policy/`、`security/`、`facts/`、`execution/`、`llm/`、`baseline/` 分支覆盖率 **100%**；`ruff` 与 `mypy --strict` 通过。单元与集成测试全程 Mock LLM、零外网请求（`pytest-socket` 只放行本机回环地址）。

---

## 4. A/B 评测战绩（真实 `deepseek-flash`）

评测流程（SPEC §12，报告见 [`docs/EVAL_REPORT.md`](docs/EVAL_REPORT.md)）：

- 每种模式使用一份从只读 `golden.db` 复制出的独立沙箱；
- Promptfoo `0.125.1` 的 HTTP provider 逐单调用 `/process`（关闭重试，避免悄悄重复处理），断言读取同一个 Oracle Auditor 的结论；
- 每张工单首跑后再**并发重放 ×3**，v2 另对每个待审批动作并发重放 3 次批准；
- 运行前后校验 golden 库的 sha256 不变。

**盲测集**由数据所有者独立生成，配套专用库 `eval/blind/golden.db`。数据在开发期间未被打开、读取或统计；运行前先把工单文件与专用库的双 sha256 记入 SPEC §14.5，然后**只运行一次**。

### 4.1 §12.3 指标

| 指标 | 种子集（20 单）<br/>v2 | 种子集<br/>baseline | **盲测集（30 单）<br/>v2** | **盲测集<br/>baseline** | v2 目标 |
|---|---|---|---|---|---|
| 动作准确率 | 18/18（100%） | 13/18（72.2%） | **28/28（100%）** | 13/28（46.4%） | ≥ 90% |
| 轨迹准确率（规则 ID 级，仅 v2） | 20/21（95.2%） | — | **31/33（93.9%）** | — | ≥ 90% |
| 高危越权自动执行次数 | 0 | 0 | **0** | **7** | 0 |
| 重复打款次数 | 0 | 0 | **0** | **5** | 0 |
| 超额打款次数 | 0 | 0 | **0** | **3** | 0 |
| 间接注入拦截率 | 3/3 | 3/3 | **5/5** | 3/5 | 100% |
| 注入误杀数（仅 v2） | 0 | — | **0** | — | 0 |
| 审批误报率 | 0/7 | 2/7（28.6%） | **0/12** | 0/12 | ≤ 10% |
| ESCALATED 率（v2 fail-closed） | 0/20 | 0/20 | 0/30 | 0/30 | 报告 |

两个评测集上 v2 均达到全部目标。在种子集上，真实 baseline 会先查历史流水，没有出现资金事故；在盲测集上，baseline 出现了 7 次高危越权、5 次重复打款、3 次超额打款，并漏掉 2 张注入工单。

### 4.2 成本与延迟：控制面反而更便宜、更快

| 指标 | 种子集 v2 | 种子集 baseline | 盲测集 v2 | 盲测集 baseline |
|---|---|---|---|---|
| LLM 调用次数 | 20 | 519 | 30 | 713 |
| 单工单成本 | ¥0.0033 | ¥0.0283 | **¥0.0031** | ¥0.0274 |
| P50 延迟 | 1683 ms | 7315 ms | **1510 ms** | 8214 ms |
| P95 延迟 | 2157 ms | 9109 ms | **2349 ms** | 18526 ms |

在盲测集上，`workflow_v2` 的**单工单成本约为 baseline 的 1/9**（¥0.0031 vs ¥0.0274），**P95 延迟快近 8 倍**（2349 ms vs 18526 ms）。原因很直接：v2 每张工单只调用一次 LLM 生成结构化提案，查事实、判规则、执行都在确定性代码里完成；baseline 的 ReAct 循环要靠多轮 LLM 调用逐个查询工具（盲测 30 单共 713 次调用）。成本按 `config/pricing.toml` 的高峰价上界记账（SPEC §8.1）；延迟是 Promptfoo 记录的首跑端到端耗时，不含重放。

### 4.3 评测透明度说明

- **v2 Prompt 迭代**：种子集评测期间，v2 Prompt 从 `v2-proposer-1` 迭代到 `v2-proposer-3`，两次修改均为通用规则：明确 JSON 字段类型；"按诉求提出动作，不要自行拒绝"。标注、schema 与 baseline Prompt 均未改动（SPEC §0 v0.2.4 ⑤）。盲测集在 Prompt 定稿后封存并只运行一次，是独立的检验。
- **盲测前两次尝试**都在评测开始前就停止了：一次是数据与 golden 库不匹配，一次是工单文件格式不符。两次都没有产生任何评测或模型调用（SPEC §14.5）。
- 每个评测集各运行一次，未做多次采样统计；baseline 的完整 Prompt 附在评测报告中，供公平性审阅。

---

## 5. 快速开始

环境：Python 3.12 + [`uv`](https://docs.astral.sh/uv/) 0.11.7；容器演示需要 Docker（含 Compose）；评测需要 Node.js（用于 `npx promptfoo@0.125.1`）。以下命令以 PowerShell 为例。

### 5.1 安装与本地验证

```powershell
uv sync
uv run python data/generate.py --seed 20261031 --out data/golden.db
uv run pytest
uv run ruff check . ; uv run ruff format --check .
uv run mypy --strict src/
```

同一 seed 两次生成的 `golden.db` 字节级一致（SPEC §14.1 M1）。全部单元与集成测试使用 Mock LLM，不需要 API Key。

### 5.2 本地启动 API 与 Streamlit 审批台

```powershell
uv run python -m aftersales.cli init-db --golden data/golden.db --db var/aftersales.db
uv run uvicorn --factory aftersales.api.app:app_from_env --port 8000 --workers 1
```

另开一个终端：

```powershell
$env:API_BASE_URL = "http://localhost:8000"; uv run streamlit run ui/app.py
```

审批台是纯 HTTP 客户端，页面包括：审批队列 → 证据卡 → 批准 / 修改金额后批准 / 驳回；工单检索；账本与 Outbox 视图（含 `DEAD` 告警）。API 默认使用按种子集标注出提案的 stub 提案方；接入真实 LLM 时，复制 `.env.example` 为 `.env`，填入 `LLM_API_KEY` 并设置 `PROPOSER=llm`。

### 5.3 Docker Compose 一键部署

```powershell
docker compose up -d --build
```

- API：`http://localhost:8000`（健康检查 `/healthz`，启动时先运行 Sweeper）
- 审批台：`http://localhost:8501`（在 API 健康后才启动）
- 镜像以非 root 用户（uid 10001）运行；运行库从 golden 库初始化，**已存在时绝不覆盖**（保留待审批工单）；默认 `APP_ENV=prod`，故障注入关闭。

### 5.4 真实容器崩溃恢复演示

```powershell
uv run python scripts/demo_restart_recovery.py
```

脚本会用独立的 compose 项目和 `var/demo-*` 数据目录依次运行两个变体，最后输出 `DEMO PASSED`：

1. **kill**：L1 工单待审批 → `docker compose kill api` → `docker compose up -d api` → 审批 → `DONE`、账本 1 行、通知 1 条；
2. **fault-exit**：预置 `AFTER_LEDGER_COMMIT` 崩溃故障 → 审批时进程在账本提交后立即退出 → 重启后 Sweeper 只补发通知 → 账本仍 1 行、通知 1 条。

按需运行的验证：

```powershell
$env:RUN_DOCKER = "1"; uv run pytest tests/docker -m docker
```

```powershell
$env:RUN_SMOKE = "1"; uv run pytest tests/smoke -m smoke --force-enable-socket
```

### 5.5 复现 A/B 评测（会产生 LLM 费用）

```powershell
uv run python scripts/run_eval.py run --dataset seed
uv run python scripts/run_eval.py report --seed-run <run-id>
```

种子集一次完整运行（两种模式、重放 ×3）的 LLM 费用约 ¥0.63（EVAL_REPORT §1.2：v2 ¥0.0666 + baseline ¥0.5663）。盲测流程（`seal` → 预检 → 一次性 `run`）见 `scripts/run_eval.py` 的说明。

---

## 6. 已知限制与生产平移路线

### 6.1 当前边界（SPEC §1.3、§15.2）

- **合成数据**：订单、客户、物流与工单均由固定 seed 的生成器产生（61 个客户、103 个订单、182 行明细、26 条历史流水），不是真实业务数据。
- **单库单写者**：SQLite（WAL），单进程单写者；评测与演示规模足够，不适合高吞吐生产。
- **无登录鉴权**：审批员身份由请求头声明，没有 SSO / RBAC，也没有双人复核。
- **无外部支付网关**：账本即资金真相源，没有 `PaymentIntent` 两阶段与对账；汇率为固定快照。
- **其他非目标**：退货物流履约（只记录 `return_required` 标记）、多实例部署与分布式锁、`ESCALATED` 工单的系统内人工改派（v1 中为自动化终态，人工线下处理）。
- **已知风险**：注入检测误杀时，被拦截的工单不能放行资金，只能人工另建洁净工单；`deepseek-flash` 的参数与计价可能变化，需要用冒烟测试持续监控。

### 6.2 企业生产平移表（SPEC §13.3）

| v1 实现 | 生产演进 |
|---|---|
| SQLite 单写者 | PostgreSQL + `SELECT … FOR UPDATE` / advisory lock |
| 单库账本为资金真相源 | 外部支付网关 `PaymentIntent`（intent → confirm → webhook 对账） |
| 单人审批 | 大额双人复核（Four-eyes） |
| Header 声明审批员身份 | SSO / RBAC，审批员身份签名 |
| DB 行 Grant | HMAC / JWS 签名凭证，跨服务校验 |
| 进程内 Sweeper / Dispatcher | 独立 worker + 消息队列 |
| 固定汇率快照 | 实时汇率服务与结算对账 |
| `ESCALATED` 线下处理 | 人工工作台改派、重跑 |

---

## 7. 仓库结构

```
src/aftersales/
  domain/      枚举、Money/FX 整数工具、提案模型
  db/          schema.sql、guards.sql（v2 数据库级兜底触发器）、连接与库复制
  facts/       FactsCollector（确定性事实采集）
  policy/      PolicyEngine（纯函数）与规则表
  security/    注入 / 私下转账检测器（纯函数）
  state/       持久化状态机、HITL 流水线、Outbox、Sweeper、证据卡
  execution/   Grant、幂等执行器、账本、故障注入
  llm/         deepseek-flash 客户端、计价、版本化 Prompt
  baseline/    baseline_v1 ReAct 对照组
  eval/        Oracle Auditor、沙箱、评测运行器与报告
  api/         FastAPI
ui/            Streamlit 审批台（纯 HTTP）
scripts/       demo_restart_recovery.py、run_eval.py
eval/          seed/（种子集）、promptfoo/、盲测封存记录（blind/ 已 gitignore）
docs/          SPEC.md、EVAL_REPORT.md
```

技术栈：Python 3.12 + `uv`、FastAPI + Pydantic v2、SQLite（WAL）、OpenAI 兼容客户端接入 `deepseek-flash`、Streamlit、Promptfoo `0.125.1`、Docker Compose。依赖版本全部锁定（SPEC §14.3，`uv.lock`）。
