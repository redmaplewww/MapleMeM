# MapleMeM (shadow-memory)

> 让 Claude Code、Codex、ZCode、Antigravity 共用一份**影子记忆**——跨 Agent、跨 Session，纯本机、零依赖。

你在 A 工具里拍板的方案，B 工具下一轮就该知道；昨天聊定的约束，今天不该再问一遍。
`shadow-memory` 把散落在各 Agent 会话里的结论、约束、交接，压缩成一份 **≤450 tokens 的索引**，
每个 Agent 开工时只读这几百个 token 就能接上现场。

---

## 为什么值得用

| | |
|---|---|
| **零第三方依赖** | 只用 Python 3.10+ 标准库（`sqlite3` / `http.server` / `re` / `argparse`…）。`pip install -e .` 或 `python -m shadow_memory` 秒起，Windows / macOS / Linux 通用。 |
| **不花双份 Token** | 零 Token 直接收编 ZCode 原生记忆卡与 Codex `MEMORY.md` / `rollout_summaries/*.md`（按 `originSessionId` / `thread_id` 自动跳过已覆盖会话），仅对缺口主会话做低成本模块蒸馏；无凭据或离线时自动退化为确定性聚类。 |
| **0/1 跳极速召回** | `AGENTS.md` 内联 ≤12 条模块一句话速查（浅层问题 **0 次工具调用**直答，深层细节 **1 次原生 `Read`** 直达 `.agents/topics/<slug>.md`），工作区关键文件路径编译期自动核验。 |
| **写入即脱敏** | 所有记忆与归档流水落库前先过 `redact.py`：`sk-` / `ghp_` / `AKIA` / Bearer / JWT / 私钥块 / 手机号 / 邮箱 / 身份证 一律打码。 |
| **本机封闭** | HTTP 只绑 `127.0.0.1:17820`，无外链 CDN、无遥测、断网可用。 |
| **缓存安全** | 会话活跃（180s 内）时**不**改 `AGENTS.md`，避免打断宿主的 prompt 缓存；内容没变绝不碰 `mtime`。 |
| **可回滚** | 接入前自动 `.bak.<时间戳>` 备份；`smem uninstall --yes` 无痕移除受控块。 |

---

## 3 分钟上手

### 1. 安装

```bash
git clone https://github.com/redmaplewww/MapleMeM.git
cd MapleMeM
pip install -e .          # 得到 smem 命令；也可不装，用 python -m shadow_memory
```

验证（不需要任何第三方库）：

```bash
smem --version            # smem 0.1.0
smem status
```

### 2. 接入本机 Agent（先看预览，再落盘）

```bash
smem init                 # dry-run：只显示将要改哪些文件
smem init --yes           # 实际写入（每个文件先备份 .bak.<时间戳>）
```

会探测 4 个位置，**只改已存在的配置**（不存在就不创建，除非加 `--create-missing`）：

| Agent | 配置文件 |
|---|---|
| Claude Code | `~/.claude/CLAUDE.md` |
| Codex CLI | `~/.codex/AGENTS.md` |
| ZCode | `~/.zcode/AGENTS.md` |
| Antigravity / Gemini | `~/.gemini/GEMINI.md` |

写入的是一段**受控块**（`<!-- shadow-memory:start -->` … `<!-- shadow-memory:end -->`，4 行协作约定），
重复执行不会叠加，卸载时只删这一段。

### 3. 首次同步 + 启动

```bash
cd /path/to/your/project
smem sync --all           # 采集本机会话 + 消费 inbox + 编译 .agents/
smem start --open         # 常驻：后台同步线程 + Web 查看页（自动开浏览器）
```

`smem start` 之后：

- 每 **5 秒**消费一次 `项目/.agents/inbox.jsonl`（写记忆几乎实时生效）；
- 每 **60 秒**增量采集会话并重编译。

只想看看界面、不想常驻：`smem web`（同样会开浏览器；两者默认端口都是 `17820`，可用 `--port` 改）。

### 4. 开始记东西

```bash
smem write -k decision "订单金额一律用整数分存储，不用浮点"
smem write -k constraint "禁止在日志里打印用户手机号"
smem write -k handoff  "导出功能还差 CSV 分支没测"
```

改口（取代旧结论，旧条自动置为 `superseded` 并保留完整版本链）：

```bash
smem write -k decision --replace #63bd40 "订单金额改用 Decimal(18,2)"
```

写错了：

```bash
smem forget 63bd40 --reason "记错项目了"     # 支持 6 位短 ID 或完整 ID
smem restore 63bd40                         # 误删可恢复（Web 页也有按钮）
```

---

## 命令一览

| 命令 | 说明 |
|---|---|
| `smem init [--yes] [--create-missing] [--agent codex]` | 接入 Agent，默认 dry-run |
| `smem uninstall [--yes]` | 移除受控块，默认 dry-run |
| `smem sync [--cwd .] [--all] [--inject-agents-md] [--json]` | 采集 + 消费 inbox + 重编译 |
| `smem distill [--cwd .] [--all] [--no-llm] [--max-topics 12] [--json]` | 四层沉淀：零 Token 收编宿主原生卡 + 模块聚类压缩 + 未覆盖主会话增量蒸馏 |
| `smem backfill --all [--full-history] [--json]` | 确定性历史回填（零 LLM）：修复孤儿摘要、折叠子代理噪音、清理云同步冲突、生成全局项目地图 |
| `smem archive --sessions [--inject-agents-md] [--json]` | 全量历史会话按月归档（`sessions/archive/YYYY-MM.md` + `sessions/index.md`）并内联摘要到 `AGENTS.md` |
| `smem observe start\|run\|audit\|exclude` | 7 天对照观测（区分被动注入 `injected` 与主动读文件 `triggered_read`，自动排除临时/测试会话） |
| `smem start [--port 17820] [--open] [--no-daemon]` | 常驻守护 + HTTP 查看页 |
| `smem web [--port 17820]` | 同上，并自动打开浏览器 |
| `smem write -k <kind> <text> [--cwd .] [--replace #id] [--evidence ...] [--ttl 天]` | 写一条记忆 |
| `smem forget <fact_id> [--reason ...]` | 废弃一条记忆 |
| `smem restore <fact_id>` | 恢复被废弃的记忆 |
| `smem status [--json]` | 数据库路径、规模、项目、Agent 接入状态 |
| `smem inspect [--file MEMORY.md]` | 查看当前项目的编译结果 |

全局参数 `--db <path>` / `--home <dir>` 可以写在子命令前，也可以写在子命令后。
数据默认落在 `~/.shadow-memory/memory.sqlite`，用环境变量 `SHADOW_MEMORY_HOME` 可整体改目录。

`-k/--kind` 常用值：`decision`（拍板）、`constraint`（红线）、`preference`（偏好）、
`handoff`/`todo`（交接）、`fact`（普通事实）。索引里按这个优先级排序。

---

## 4 Tab Web 查看页

`http://127.0.0.1:17820/` — 单文件零构建，深色/浅色可切换，三栏布局：

1. **记忆账本** — 搜索（中英文 FTS5）+ 类型/状态筛选 + 「+ 手动记一条」；紧凑表格列出
   短ID / 类型 / 正文 / 来源 Agent / 更新时间 / 状态点。
2. **跨会话现场** — 顶部实时并发脉冲条（`[RUNNING]` 3 分钟内 / `[RECENT]`）+ 跨 Agent 会话时间线，
   涉及文件用胶囊展示。
3. **影子文件预览** — `MEMORY.md`（带 `xxx / 450 tokens` 实时进度条）、`decisions.md`、
   `LIVE_PULSE.md`、`inbox.processed.jsonl` 切换查看；「立即重编译」「消费 inbox」按钮。
4. **接入与状态** — 4 大 Agent 的路径 / 状态 / 已采集会话数，命令复制框，隐私说明。

右侧**非模态检查器**：点记忆行看完整正文、依据、来源，以及**可视化版本演进链**
（旧 `#id` → 新 `#id`），可「废弃 / 恢复 / 改口取代」；点会话行看摘要、末轮结论、未完事项与文件清单。

### HTTP API（同一端口）

| 方法 | 路径 |
|---|---|
| GET | `/` · `/api/status` · `/api/projects` · `/api/agents` |
| GET | `/api/facts?project_id=&kind=&status=&q=` · `/api/facts/<id>/chain` |
| GET | `/api/sessions?project_id=` · `/api/shadow?project_id=&file=MEMORY.md` |
| POST | `/api/facts`（新增/取代） · `/api/facts/<id>/forget` · `/api/facts/<id>/restore` |
| POST | `/api/sync` · `/api/compile` · `/api/inbox/consume` |

写操作完成后会自动重编译该项目，索引不会滞后。

---

## `项目/.agents/` 结构

```
项目/
├── AGENTS.md                    # ← L0 受控块：全局项目地图 + 本项目红线 + ≤12 条模块速查（0/1 跳直达，活跃期 180s 内缓存保护）
└── .agents/                     # git 自动忽略（写入 .git/info/exclude，无 git 则本地 .gitignore）
    ├── MAP.md                   # L1 模块地图（≤1,500 tokens，承接全量模块与 >12 模块溢出路由）
    ├── topics/
    │   └── <slug>.md            # L2 模块详情卡（完整结论、坑点、已核验相对路径、溯源会话 ID、已取代旧结论）
    ├── MEMORY.md                # ≤450 token 紧凑摘要索引
    ├── decisions.md             # 全量 active 记忆账本，含完整 fact_id、依据、来源与取代链
    ├── LIVE_PULSE.md            # 30 分钟内活跃会话（真实总数，展示前 10，RUNNING/RECENT）
    ├── sessions/                # L3 原始会话底账（已折叠子代理噪音，保留 2,000 字结构化结论）
    │   ├── index.md             # 项目级语义总目录
    │   ├── archive/YYYY-MM.md   # 按月主会话归档
    │   ├── s_<8位hex>.md        # 最近 15 次会话卡片
    │   └── latest.md            # 最近 15 次会话一览
    ├── inbox.jsonl              # ← 你/Agent 往这里丢一行 JSON，5 秒内被消费
    └── inbox.processed.jsonl    # 已消费归档（脱敏，保留最近 200 行）
```

`MEMORY.md` 的预算分配是**整块取舍**而非截字：优先级为 头部 → Top 3 → 最新交接 →
最近 3~5 条会话标题 → 现场脉冲。放不下的整块丢弃，不会出现半句话。

### 往 inbox 丢一条

```jsonc
{"kind": "decision", "text": "CI 只用 ubuntu-latest，不跑 Windows 矩阵"}
{"kind": "decision", "text": "改用 pnpm", "replace": "#63bd40"}
{"content": "约束也支持 content 字段", "scope": "project", "evidence": "会议纪要"}
```

`replace` / `supersedes_id` 支持 `#6位短ID` 或完整 ID。

---

## 架构

```
Claude Code ─┐
Codex CLI  ──┼─→ collectors/（零 Token 解析）
ZCode DB   ──┘        │
                      ▼
              store.py  SQLite WAL + FTS5(CJK bigram)
               │  ▲            │
   inbox.jsonl ┘  └─ 版本链 / 去重(Jaccard≥0.80) / TTL 过期
                      ▼
              compiler.py  450 token 软预算 + 6 位短 ID
                      │
        ┌─────────────┼──────────────┐
        ▼             ▼              ▼
  .agents/MEMORY.md  AGENTS.md   api.py (127.0.0.1:17820)
  decisions.md       受控块       └→ web_ui.py 单页 4 Tab
  LIVE_PULSE.md
```

关键设计：

- **去重**：字符 bigram Jaccard ≥ 0.95 自动合并（同项目 + 同 scope + 同 kind），保留原始主句并把两次表述追加进 `evidence`，避免误合并相似但不同的结论。
- **取代**：`supersedes_id` 双向指针（`superseded_by`），`get_fact_chain()` 按指针拓扑行走，不依赖时间戳排序。
- **中文检索**：FTS5 `unicode61` 会把整串汉字当一个词，因此索引与查询都做 bigram 展开（`影子记忆` → `影子 子记 记忆`），实现子串命中。
- **缓存安全**：180s 内有活跃会话就推迟 `AGENTS.md` 更新（`agents_md_deferred=True`）；内容相同则不写文件。

---

## 真实工作区端到端实测（2026-11-29）

> 注：早期 README 中的「10/10 盲测 100%」来自前代 `agent-hub` 受控测试环境，并非独立版 MapleMeM 的真实工作区结果，现已替换为独立版在真实生产工作区的实测口径与失败归因。

在 2 个真实日常工作区（物理仿真/ML 工作区与 GROMACS 工程工作区，零临时目录、零提示词暗示 `.agents/`）运行 **16 组独立会话**（ZCode 默认模型 `deepseek-v4-flash` + Codex CLI `GPT-6` 跨 Agent 验证）：

| 评估分层 | 实测结果（严格端到端完成） | 说明与归因 |
|---|---|---|
| **Tier 1 · 内联 `AGENTS.md` 召回（全局地图 / 项目红线 / 交接）** | **6 / 6（100%）** | 其中排除宿主原生 auto-memory 重叠后的**纯 MapleMeM 独立贡献为 4 / 4（100%）**，含 2 组 ZCode→Codex 跨 Agent 直接命中并引用 `#53fc26` / `#bb3ebd`（0 次多余文件读取）。 |
| **Tier 2 · 深层历史按月归档召回（`sessions/archive/YYYY-MM.md`）** | **2 / 7（28.6%）** | ZCode 侧 **5 / 5（100%）** 主动定位并检索了月度归档，但其中 4 次在 180s 内超时（主要因早先 `strip_code` 误删行内反引号导致追查源码，以及模型在超大目录做 20+ 次冗余复核；修复 `clean_prose` 后复测已准确输出并引用归档行号）；Codex 侧 **0 / 2**，因用户全局 `AGENTS.md` 存在 3 套旧开工仪式互相竞争消耗前 8 轮工具调用。 |
| **总体真实召回率（Tier 1 + Tier 2 合并）** | **8 / 13（61.5%）** | 真实工作区下「内联层」稳定高命中，「深层归档层」仍受宿主多套开工仪式竞争与模型过度复核影响。 |
| **成本负样本（`ls` / 纯计算题不应读记忆）** | **0 / 3 误读（0.0%）** | ZCode 2 组 + Codex 1 组均未触发任何 `.agents/` 文件读取。 |

---

## 测试

```bash
python -m pytest -v       # 7 个测试文件共 224 个用例，全部使用 tmp_path 隔离，绝不碰真实 ~/.zcode 等目录
```

---

## 卸载

```bash
smem uninstall --yes      # 先备份，再移除受控块；只含受控块的文件会被删掉
```

数据删不删由你决定：`rm -r ~/.shadow-memory`（Windows：删除 `%USERPROFILE%\.shadow-memory`）。
每个项目里的 `.agents/` 也可以直接删。

---

## License

MIT