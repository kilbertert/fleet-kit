# fleet-kit

> **Read-only GitHub Actions mirror (@v1).** Machine-projected from the upstream L0 governance kernel. Never hand-edit this repository; make changes upstream and regenerate the mirror.

给已有仓库接入一项确定性门禁，不必接管它的 CI。消费仓保留自己的测试、工作流和必需检查名；用 `.fleet-kit.json` 声明规则，在现有 job 中调用 `kilbertert/fleet-kit/actions/policy-gate@v1`。本仓是只读分发产物，修复从源仓单向投影。

| 想解决的问题 | 选用的入口 |
| --- | --- |
| ADR 是否说明了取舍？路径有没有重叠归属？ | 在原 `Workflow policy` job 中调用 `actions/policy-gate@v1` |
| 全量回归太慢，又不能漏测跨域调用 | 依次使用 `actions/ci-plan@v1`、`actions/ci-shard@v1`、`actions/ci-verify@v1`，保留末端 `verify` job |
| 多个工作树会不会写同一个文件？ | 按[域派单规程](skills/domain-dispatch/SKILL.md)划分写集，用拓扑命令执行验收 |
| 决策索引、文档引用和归档是否仍有效？ | 独立子包 `packages/doc-gc/`；按需调用 `doc-lifecycle-pr.yml@v1` 或 `doc-lifecycle-audit.yml@v1` |

本地重现策略检查，在本分发目录运行：

```sh
python3 packages/fleet_core/policy_gate.py --repo /path/to/consumer --all
```

内核只需 Python 3.11+ 标准库及 Git；文档生命周期工具另行安装。没有域配置的仓库不用为了 ADR 检查先做一次域划分。镜像、规格树与分支清理也可分别通过 reusable workflow 接入。实现边界、版本升级及检查名兼容见[架构说明](docs/architecture.md)。
