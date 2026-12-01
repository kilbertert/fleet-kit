# 消费仓声明规则，分发包执行规则

旧脚手架把检查脚本与工作流复制到每个仓库。一次消费端微调，就可能让下次基于文本锚点的升级失效。现在消费仓只保留声明式配置、薄调用器和自己的业务检查；分发仓提供确定性工具，不运行模型，也不依赖交互式开发沙箱。

## 从配置到判定

`packages/fleet_core/` 是统一的 Python 3.11+ 标准库内核。入口 `policy_gate.py` 通过 `config.py` 读取配置，调用 `adr_check.py` 校验决策记录，按需检查拓扑、CI 契约并运行项目自定义命令。自定义命令以调用者权限执行，只有可信配置才能进入该环节。

`domain_topology.py` 把路径映射到所有者；`domain_hook.py` 把有限的拓扑上下文交给 SessionStart。提示不是授权：在并行工作树中仍需按[派单协议](DOMAIN-DISPATCH.md)执行写集检查。`ci_gate.py` 则从变更基线决定测试档位、分配分片并汇总报告。路径归属是写权限，不是测试依赖图。

文档生命周期另有发布和依赖边界：`packages/doc-gc/` 使用 PyYAML 读取文档元数据，按消费仓的 `docs/doc-lifecycle.json` 检查索引、引用和归档。先审阅归档计划，再显式应用；不使用该能力的仓库无需引入 YAML 解析库。

## 保留调用者的检查名

- Ruleset 按名匹配的 job 留在业务仓。`Workflow policy` 内调用 `actions/policy-gate@v1`；分片作业使用 `actions/ci-plan@v1` 和 `actions/ci-shard@v1`，最后在原 `verify` 内调用 `actions/ci-verify@v1`。替换底层实现不需要改 Ruleset。
- 不依赖精确 job 名的能力直接调用 `.github/workflows/` 下的 reusable workflow，例如文档审计、规格树、镜像和分支维护。交互式派单使用 `skills/domain-dispatch/SKILL.md`，不把脚本拷入业务仓。
- `@v1` 是兼容主版本入口。保持现有 action 输入、输出及工作流入口；不兼容变更另开主版本。浮动引用会接收后续兼容更新，需要固定复现时选择已验证的具体版本。

[0015](adr/0015-fleet-kit-zero-copy-deterministic-governance.md) 解释为何取消脚本复制；[0016](adr/0016-opt-in-domain-topology-and-write-scope-gate.md) 定义谁能改什么；[0017](adr/0017-zero-copy-ci-sharding-and-preemptive-review-protocol.md) 定义这些改动如何通过回归门禁。
