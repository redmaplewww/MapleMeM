# MapleMem (`shadow-memory` v0.2.0)

> 让 Claude Code、Codex CLI、ZCode、Antigravity 共用一份**跨工具影子记忆**——0/1 跳极速召回、默认开启闲时学习与每晚自动整理，纯本机、零第三方依赖。

你在 A 工具里踩过的坑与拍板的方案，切到 B 工具下一轮就该直接知道；原生工具漏记的那一半项目，闲时自动替你补齐并压缩归档。

---

## 核心特性

| 能力 | 设计与工程边界 |
| :--- | :--- |
| **零第三方依赖** | 100% Python 3.10+ 标准库实现（`sqlite3` WAL + FTS5 CJK Bigram + `http.server`）。`pip install -e .` 秒装即用，Windows / macOS / Linux 通用。 |
| **原生记忆 0-Token 复用** | 直接收编 ZCode 原生记忆卡与 Codex `MEMORY.md` / `rollout_summaries/*.md`（含 Windows `\\?\` UNC 路径归一），按 `originSessionId` / `thread_id` 自动去重，绝不为同一会话花双份 Token。 |
| **0/1 跳渐进披露** | `AGENTS.md` 内联 ≤12 条模块一句话速查（浅层问题 **0 次工具调用**直答，深层细节 **1 次原生 `Read`** 直达 `.agents/topics/<slug>.md`），编译期自动解析工作区真实相对路径，杜绝 `find/grep` 盲搜。 |
| **从对话中学习（默认开启）** | 自动扫描近 7 天内静默完结（≥20 分钟）的未覆盖主会话，提炼高价值候选记忆进入 `pending` 待确认收件箱；**确认前对所有 Agent 完全不可见**（亦可切 `auto` 自动生效）。 |
| **每晚整理与压缩（默认开启）** | 凌晨 02:00 窗口（或夜间关机后跨 24h 空闲 ≥15 分钟补跑）自动执行：0-Token 近似去重、>14 天过期交接归档、死路径清理、>10 模块横向聚类、>2,200 tokens 肥卡脱水；**手写记忆与置顶记忆（`smem pin`）硬锁免疫**，全程保存前后快照支持一键撤销（`smem consolidate --undo`）。 |
| **自带 Agent Skill** | 仓库内置 [`skills/maplemem/SKILL.md`](skills/maplemem/SKILL.md)，执行 `smem init --yes` 时自动同步至本机已存在的 `~/.agents/skills`、`~/.claude/skills`、`~/.codex/skills`、`~/.gemini/config/skills` 与 `~/.zcode/skills`。 |
| **本机封闭与自动脱敏** | 服务仅监听 `127.0.0.1:17820`，无外链 CDN、无遥测；所有入库文本先经 `redact.py` 拦截 `sk-` / `ghp_` / `AKIA` / Bearer / JWT / 私钥块 / 手机号 / 邮箱 / 身份证。 |

---

## 3 分钟上手

### 1. 安装

```bash
git clone https://github.com/redmaplewww/MapleMeM.git
cd MapleMeM
pip install -e .          # 获得 smem 命令；也可直接运行 python -m shadow_memory
```

### 2. 接入本机 Agent 与安装 Skill

```bash
smem init                 # dry-run：预览将写入哪些 Agent 配置与 Skill 目录
smem init --yes           # 实际写入（自动生成 .bak.<时间戳> 备份，并安装 maplemem SKILL.md）
```

探测并维护以下全局指令受控块（4 行极简路由约定，重复执行幂等不叠加）及对应 Skill 目录：

| Agent | 全局指令文件 | 自动同步 Skill 目录（若父目录存在） |
| :--- | :--- | :--- |
| Claude Code | `~/.claude/CLAUDE.md` | `~/.claude/skills/maplemem/SKILL.md` |
| Codex CLI | `~/.codex/AGENTS.md` | `~/.codex/skills/maplemem/SKILL.md` |
| ZCode | `~/.zcode/AGENTS.md` | `~/.zcode/skills/maplemem/SKILL.md` |
| Antigravity / Gemini | `~/.gemini/GEMINI.md` | `~/.gemini/config/skills/maplemem/SKILL.md` |
| 通用跨端规范 | — | `~/.agents/skills/maplemem/SKILL.md` |

### 3. 首次历史沉淀与常驻启动

```bash
smem backfill --all --full-history   # 零 LLM 扫描全机历史会话、修复归属、生成全局项目地图
smem distill --all                   # 0-Token 收编原生记忆卡 + 增量蒸馏缺口主会话为模块卡
smem start --open                    # 启动后台守护（含闲时学习与每晚整理）+ 打开 :17820 管理台
```

### 4. 日常读写、置顶与整理

```bash
# 手写结论、置顶保护、改口取代与恢复（手写与置顶条目永不被自动整理覆盖或归档）
smem write -k decision "订单金额一律用 Decimal(18,2) 存储，禁止 float"
smem pin 63bd40                                        # 置顶锁定（--unpin 解除）
smem write -k decision --replace #63bd40 "改用整数分存储"
smem forget 63bd40 --reason "记错项目" && smem restore 63bd40

# 审批「从对话中学习」提炼的待确认候选
smem review                                            # 查看待确认候选列表
smem review --approve 8a12f0                           # 确认单条并重编译生效（或 --approve-all / --reject）

# 闲时整理、预览与一键回滚
smem consolidate --all --dry-run                       # 零改动预览将合并/归档/脱水的条目
smem consolidate --all                                 # 立即执行整理并记录快照
smem consolidate --undo                                # 一键无损回滚最近一次整理

# 查看或调整双引擎默认开关与阈值
smem settings                                          # 默认 learn=on (review), consolidate=on (02:00)
```

---

## 命令一览

| 命令 | 说明 |
| :--- | :--- |
| `smem init [--yes] [--create-missing] [--agent ...]` | 注入 4 行受控路由块并同步 `shadow-memory` Skill |
| `smem uninstall [--yes] [--clean-projects]` | 备份后无痕移除受控块与已同步的 Skill |
| `smem start [--port 17820] [--open] [--no-daemon]` | 常驻守护（5s inbox + 60s 同步 + 非阻塞闲时学习/每晚整理）+ Web 台 |
| `smem settings [--learn on\|off] [--approval-mode review\|auto] [--consolidate on\|off] [--hour 0..23]` | 查看或修改自动化开关与策略参数 |
| `smem review [--learn-now] [--approve <id> \| --reject <id> \| --approve-all]` | 管理完结对话提炼的 `pending` 候选记忆 |
| `smem consolidate [--cwd . \| --all] [--dry-run] [--undo [run_id]] [--no-llm]` | 四步记忆整理压缩、零副作用预览与批次快照回滚 |
| `smem pin <fact_id> [--unpin]` | 置顶保护指定记忆，豁免自动合并、脱水与过期淘汰 |
| `smem write / forget / restore / search / list` | 记忆增删改查、版本链演进与中英文双字节全文检索 |
| `smem distill [--cwd . \| --all] [--no-llm] [--max-topics 12]` | 原生记忆 0-Token 收编 + 模块聚类 + 缺口会话增量蒸馏 |
| `smem backfill --all [--full-history]` | 确定性历史会话归属修复、云同步冲突清理与全局项目地图生成 |
| `smem archive --sessions [--inject-agents-md]` | 按月生成会话归档与语义目录 |
| `smem observe start\|run\|audit\|exclude` | 7 天前后对照触发率/引用率观测与评测会话排除 |

---

## 5 Tab 本地管理台（`http://127.0.0.1:17820/`）

零构建单文件离线页面（支持深浅色切换，无外部请求）：
1. **记忆账本**：中英文 FTS5 检索、范围/类型/状态（含 `pending` / `archived`）筛选、`置顶 / 手写` 标记与右侧版本演进链检查器。
2. **跨会话现场**：30 分钟并发脉冲条（`RUNNING` / `RECENT`）与跨 Agent 会话时间线，支持一键转为决策或交接记忆。
3. **待确认**：集中审阅「从对话中学习」提炼的候选记忆，支持在线改字生效、单条忽略与一键全部确认。
4. **影子文件**：实时预览 `MEMORY.md`、`MAP.md`、`AGENTS.md`、`decisions.md`、`LIVE_PULSE.md` 与 Token 预算占用条。
5. **接入与状态**：顶部内置**「记忆自动化」双开关控制面板**（支持一键预览整理变更胶囊、立即整理、撤销上次整理），下方展示本机 Agent 接入状态与 7 天观测报表。

---

## `项目/.agents/` 渐进披露文件结构

```text
项目根目录/
├── AGENTS.md                    # L0 受控块：全局项目地图 + 红线 + ≤12 条模块速查（≤1,100 tokens，活跃 180s 内延迟写保护缓存）
└── .agents/                     # 自动写入 .git/info/exclude，不污染业务 Git 提交
    ├── MAP.md                   # L1 模块地图（≤1,500 tokens，承接 >12 模块溢出导航）
    ├── topics/<slug>.md         # L2 模块详情卡（结论、坑点、已核验相对路径、溯源会话 ID、已取代历史）
    ├── MEMORY.md                # ≤450 tokens 紧凑摘要索引
    ├── decisions.md             # 全量 active 记忆账本与取代链
    ├── LIVE_PULSE.md            # 30 分钟内跨端活跃会话脉冲
    ├── sessions/                # L3 原始主会话按月归档（已自动折叠子代理噪音）
    └── inbox.jsonl              # 异步写入队列（5s 内消费落库并脱敏归档至 inbox.processed.jsonl）
```

---

## 真实工作区端到端评测（v0.2.0）

在全量沉淀后的 **8 个不重叠真实生产工作区**（涵盖 0 原生卡纯蒸馏项目、ZCode 高密原生卡融合项目、Codex `\\?\` 抢救卡项目及百级子代理折叠项目，共 **48 张模块卡**、**32 项独立深层技术事实分母**）执行全新会话端到端盲测：

- **关键事实召回率**：**`32 / 32 (100.0%)`**（含仅存于 `.agents/topics/<slug>.md` L2 正文的深层参数与故障根因）
- **出处溯源率**：**`8 / 8 (100.0%)`**
- **无关模块多读率**：**`0 / 48 (0.0%)`**（精准点读 14 张目标模块卡，盲搜 `Bash` 次数为 `0`）
- **响应速度**：全员 **2 轮**模型交互收敛，中位首字响应 **`TTFA = 13.72s`**（原生 `Read` 单次耗时 `0.06s–0.22s`）

---

## 测试与卸载

```bash
# 运行完整隔离测试套件（9 个测试文件，全部基于 pytest tmp_path 隔离，绝不触碰真实生产目录）
python -m compileall -q shadow_memory tests
python -m pytest -q

# 无痕卸载（先备份再移除各 Agent 全局受控块与已安装的 Skill）
smem uninstall --yes
```

---

## License

MIT
