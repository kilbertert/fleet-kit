# `fleet-kit` 架构与薄壳分发契约

本文档定义 `kilbertert/fleet-kit`（Layer 2）的设计边界、分发模型与演进阶段，对应 `server-development-consensus` ADR 0009 与本仓 [ADR 0015](adr/0015-fleet-kit-zero-copy-deterministic-governance.md)。

## 1. 为什么放弃“拷贝式脚手架 + 锚点补丁脚本”

旧 `afk-bootstrap`（至 `legacy-afk-1.7.39`）向每个消费仓拷贝 ~55 个 `.sandcastle/*` 脚本与 9 条 workflow，导致：
1. **模板漂移与升级窒息**：需要 266 KB 的 `upgrade-afk.sh` 做文本锚点打补丁，消费仓微调后即冲突；
2. **重资产零产出**：实测 `AI-Ops`、`genesis-evidence`、`Health-Flow` 近 1~3 个月内，重型 AFK 写码/评审沙箱流水线有效产出为 `0`，且定时 `architecture-review` 75%~80% 失败或取消；
3. **高价值资产被误绑**：每天真正在护航的 `Doc-GC`、`Workflow policy`、`Spec-Tree`、`GitLab Mirror`、`PR 分支清理` 全部是 100% 确定性工具，根本不依赖 `@ai-hero/sandcastle` 或 Docker 沙箱。

## 2. 强外置薄壳契约（Thin-Shell Contract）

接入 `fleet-kit` 的业务仓仅允许保存三类文件：
1. **声明式配置**：如 `docs/doc-lifecycle.json`、`.fleet-kit.json`；
2. **薄调用器 workflow**：每个能力 15~25 行 YAML，直接引用 `kilbertert/fleet-kit/... @v1`；
3. **项目私有文档与业务脚本**：放在项目自己的 `docs/`、`tools/` 目录，**严禁**与平台配置混放。

禁止把 `fleet-kit` 的源码、核心检查脚本或完整编排 YAML 拷贝进业务仓。

## 3. 版本与分发策略

- **PUBLIC 仓库前提**：`kilbertert` 为 GitHub 个人账号，因此 `fleet-kit` 保持 PUBLIC，确保下属 PUBLIC 与 PRIVATE 业务仓都能跨仓调用 Reusable Workflows 与 Composite Actions。
- **主版本浮动标签 `@v1`**：非破坏性修复与向后兼容增强在发布 `v1.x.y` 后同步快进 `v1` 标签，全舰队自动生效；破坏性契约变更升 `@v2`。`fleet-kit` 自身 CI 对所有子包与动作运行全量单测兜底。
- **双语言原生薄分发（零私有制品库）**：
  - **GitHub Actions**：
    - 非 Ruleset 强绑定能力 → **Reusable Workflows**（`.github/workflows/<cap>.yml@v1`）；
    - 受 Ruleset 精确检查名（`Workflow policy`、`verify`）强绑定的门禁 → **Composite Actions**（`actions/policy-gate@v1`、`actions/ci-plan@v1`、`actions/ci-shard@v1`、`actions/ci-verify@v1`），保证业务仓无需修改 Ruleset 即可零中断迁移与水平分片提速（见 [ADR 0017](adr/0017-zero-copy-ci-sharding-and-preemptive-review-protocol.md)）。
  - **本地 CLI**：
    - Python 子包（`packages/doc-gc`）通过 `uvx --from git+https://github.com/kilbertert/fleet-kit.git@v1#subdirectory=packages/doc-gc doc-gc` 运行；
    - Node 子包（`packages/policy-gate`）通过原生 Node 22 ESM 直接运行（含 `policy-gate.mjs`、`adr-check.mjs`、可选正交域写集门禁 `domain-topology.mjs`、跨端 `SessionStart` 无感注入适配器 `domain-topology-hook.mjs` 与确定性 CI 分档/分片/JUnit 聚合工具 `ci-gate.mjs`，详见 [docs/DOMAIN-DISPATCH.md](DOMAIN-DISPATCH.md)、[ADR 0016](adr/0016-opt-in-domain-topology-and-write-scope-gate.md) 与 [ADR 0017](adr/0017-zero-copy-ci-sharding-and-preemptive-review-protocol.md)）。
  - **可复用 Agent Skill**：
    - `skills/domain-dispatch/SKILL.md` 提供跨仓库可复用的正交域与四波次派单规程，可在宿主侧按软链接挂载给交互式智能体，无需向业务仓拷贝。

## 4. 演进路线

- **Phase 0**：三仓停用空转 AFK workflow；本仓打标签 `legacy-afk-1.7.39` 并改名 `fleet-kit`；对齐 `server-development-consensus` ADR 0009。
- **Phase 1**：抽离 `packages/doc-gc` + `doc-lifecycle.yml@v1`，按 `AI-Ops` → `genesis-evidence` → `ranlei-blog` 三仓梯度实测验证。
- **Phase 2**：收口 `policy-gate`、`spec-tree`、`gitlab-mirror`、`cleanup-closed-pr-branch`、`sync-open-prs` 至 `@v1`；三仓彻底删除 `.sandcastle/`；本仓清空 `upgrade-afk.sh` / `bootstrap-afk.sh` / `scaffold/`。
