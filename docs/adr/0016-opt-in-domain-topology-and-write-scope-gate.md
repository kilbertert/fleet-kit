---
status: accepted
---

# 0016：拓扑按需声明，写集在工作树中锁定

## Context

并行修改最容易冲突的往往是共享契约、版本号和索引，而不是业务实现本身。仅按功能名称切分工作，不能说明这些路径该由谁写。

## Decision

在 `.fleet-kit.json` 中按需声明 `domain_topology`。每个域用 globs 和可选排除项定义路径，用 kernel、stream、platform、verifier 区分职责。开启 `require_full_coverage` 时，每个跟踪文件必须恰好归属一个域；`serial_paths` 标出只能串行修改的热点。

`packages/fleet_core/domain_topology.py --self-check` 检查声明；策略门禁在没有拓扑时跳过该项。`--classify` 解释变更涉及的域，不禁止跨域 PR；并行工作树使用 `--enforce --allow` 拒绝越界写入。SessionStart 适配器提供上下文，不能代替硬检查。

按 `skills/domain-dispatch/SKILL.md` 先稳定共享契约，再并行处理互不重叠的写集；独立验证后由一人串行办理发布。单会话修复不必经过四波派单。

## Alternatives Considered

要求每个 PR 只改一个域，会拆散必须同步变更的接口和调用者。为每个仓库复制专用检查器则重新引入版本漂移。把所有权保留在配置中，可以共用检查器而不统一业务目录。

## Consequences

并行作者可以在提交前收到具体越界路径。采用完整覆盖的仓库必须随新增文件更新归属；修改串行索引需由整合者协调。写集互斥不证明运行时依赖互不相交。
