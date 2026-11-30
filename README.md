# fleet-kit

`kilbertert/fleet-kit`（原 `kilbertert/afk-bootstrap`）是面向自有仓库舰队的**跨仓确定性工程治理与交付套件（Layer 2）**。

它遵循 **Fleet-First + 最薄可行平台（TVP）+ 强外置薄壳（Thin-Shell）** 原则：
- **100% 确定性**：零 LLM 调用、零 `@ai-hero/sandcastle` 沙箱、零 Docker 沙箱构建；交互式 AI 研发、评审与长任务归 Layer 3（官方 `agy` / `Codex` 订阅 + `Agent-Team-Memory`）。
- **零脚本拷贝**：业务仓不再拷贝工具脚本或几百行 workflow YAML，仅保留声明式配置 + 10~25 行薄调用器，通过浮动主版本标签 **`@v1`** 一处升级、全舰队生效。
- **按需独立接入（Opt-in）**：每个能力模块相互独立，不跑 AFK 或没有 `llmdoc/` / `docs/adr/` 的纯业务老仓也能 1 分钟单独接入单个模块。

## 三层生态边界

| 层级 | 仓库 / 载体 | 职责 |
| :--- | :--- | :--- |
| **Layer 1：宿主机与交付基线** | `server-development-consensus` + 本地 `fleet-ops` | 宿主机/账号边界、受管 Git Hooks、Worktree 生命周期、端口注册表、多机运维账本 |
| **Layer 2：跨仓确定性治理与交付套件** | **`kilbertert/fleet-kit`（本仓，PUBLIC）** | 跨仓零拷贝可复用治理：`Doc-GC`、`Policy & ADR Gate`、`Spec-Tree`、`Delivery & Repo Hygiene` |
| **Layer 3：记忆与交互式 AI 研发面** | `Agent-Team-Memory`（PRIVATE）+ 官方 `agy` / `Codex` | 跨项目工程记忆、日常开发、评审、`/goal` / `/swarm` / `/schedule` |

## 能力模块（按需 Opt-in，`@v1` 已发布）

| 模块 | 分发形态 | 适用场景 | 状态 |
| :--- | :--- | :--- | :--- |
| **`Doc-GC`**（`packages/doc-gc`） | Python CLI（`uvx`）+ Reusable Workflows `doc-lifecycle-pr.yml@v1` / `doc-lifecycle-audit.yml@v1` | 文档写入门禁、失鲜/幽灵引用检测、一键冷归档（支持本仓/外仓）、周期体检滚动台账 | `@v1` 已上线 |
| **`Policy & ADR Gate`**（`packages/policy-gate`） | Node CLI + Composite Action `actions/policy-gate@v1` | `.fleet-kit.json` 契约校验、ADR 门禁、可选正交域拓扑与写集锁（`domain-topology.mjs`）、可选 CI 门禁契约自检（`ci-gate.mjs`）及自定义确定性检查；保持 GitHub Ruleset 检查名 `Workflow policy` 零中断 | `@v1` 已上线 |
| **`CI Gate & Sharding`**（`packages/policy-gate/ci-gate.mjs`） | Node CLI（`fleet-ci-gate`）+ Composite Actions `actions/ci-{plan,shard,verify}@v1` | 三点 merge-base 分档与路径路由（兼容 `pull_request`/`merge_group`）、LPT 均衡水平分片、多 XML 聚合门禁（保持 Ruleset 必需检查名 `verify` 零中断，见 [ADR 0017](docs/adr/0017-zero-copy-ci-sharding-and-preemptive-review-protocol.md)） | `@v1` 已上线 |
| **`Domain Dispatch`**（`skills/domain-dispatch` + `docs/DOMAIN-DISPATCH.md`） | 跨仓通用 Agent Skill + `fleet-domain-topology` CLI | 正交域主权划分（`kernel`/`stream`/`platform`/`verifier`）、单会话 vs 四波次多智能体派单与并行 worktree 写集硬锁 | `@v1` 已上线 |
| **`Spec-Tree`** | Reusable Workflow `spec-tree.yml@v1` | 规格树锚点漂移校验 | `@v1` 已上线 |
| **`Delivery & Repo Hygiene`** | Reusable Workflows `gitlab-mirror.yml@v1` / `cleanup-closed-pr-branch.yml@v1` / `sync-open-prs.yml@v1` | GitLab 镜像同步、关闭未合入 PR 分支安全清理、Open PR 状态汇总与受控同步 | `@v1` 已上线 |

## 历史版本归档

原 `afk-bootstrap`（复制粘贴式 `.sandcastle/` 脚手架 + 266 KB `upgrade-afk.sh`）已正式退役并从 `main` 清除，完整历史快照永久封存于只读标签 **`legacy-afk-1.7.39`**。架构决策详见 [docs/architecture.md](docs/architecture.md) 与 [ADR 0015](docs/adr/0015-fleet-kit-zero-copy-deterministic-governance.md)。
