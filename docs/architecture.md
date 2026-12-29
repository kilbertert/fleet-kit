# 消费仓声明规则，分发包执行规则

旧脚手架把检查脚本与工作流复制到每个仓库。一次消费端微调，就可能让下次基于文本锚点的升级失效。现在消费仓只保留声明式配置、薄调用器和自己的业务检查；分发仓提供确定性工具，不运行模型，也不依赖交互式开发沙箱。

## 从配置到判定

`packages/fleet_core/` 是统一的 Python 3.11+ 标准库内核。入口 `policy_gate.py` 通过 `config.py` 读取配置，调用 `adr_check.py` 校验决策记录（`--base` 模式下默认强制已采纳 ADR 具备 Context/Decision/Alternatives/Consequences 四节，可通过 `policy_gate.adr_require_decision_skeleton: false` 显式关闭，但仍保留 Alternatives 要求），按需检查拓扑、CI 契约并运行项目自定义命令。自定义命令以调用者权限执行，只有可信配置才能进入该环节。

`domain_topology.py` 把路径映射到所有者；`domain_hook.py` 把有限的拓扑上下文交给 SessionStart。提示不是授权：在并行工作树中仍需按[派单协议](DOMAIN-DISPATCH.md)执行写集检查。`ci_gate.py` 则从变更基线决定测试档位、分配分片并汇总报告。路径归属是写权限，不是测试依赖图。

文档生命周期独立发布：`packages/doc-gc/` 按消费仓的 `docs/doc-lifecycle.json` 检查索引、引用和归档。标准库读取器支持块映射、序列、标量列表和文本块，不解析 YAML 标签或别名。先审阅归档计划，再显式应用。冲突、技能和架构规则均为 `fleet.config/v1` 可选项，缺省不启用。

## 选择要锁定的契约

- `onboard.py` 只补缺失项。最小配置生成所有权和分片规则，标准配置加工作区检查，`full-aiops` 再登记版本写入权，按现有目录启用决策与经验检查。自动识别的构建系统只用于选择测试文件，不执行仓库脚本。
- `conflict_surface.py` 的 `removed`、`exclusive`、`serial`、`shared` 是互斥路径表，每项必填 `why`。只有 `removed` 阻断合入。报告使用 Git merge-tree 的 NUL 分隔路径；未登记的多人冲突按 `hotspot_threshold`（默认 2）区分文本热点和普通源码，锁文件算源码。
- `workspace_hygiene.py` 通过 `policy_gate.workspace_skills` 校验 `.agents/skills.json` 的 `entries[].path` 与技能目录；`auto` 在任一技能入口存在时激活。提交凭据使用 `commit_ledger.mode`（`off`、`tagged`、`required`），以 `ticket_field`、`ticket_patterns` 和 `required_fields` 描述正文。匹配区分大小写；需要忽略大小写时在模式开头加 `(?i)`。策略门禁按命令行、环境变量、`default_branch` 的顺序选择基线；`--all` 无基线时只检查工作树，明确提示未核对提交区间。
- `gate_integrity.py` 独立审计合并基点至目标提交的差异。跳过或移走测试、占位实现、削弱断言、绕过检查和放宽阈值均需复核。按规则豁免须同时提交具体的 `--allow-reason`，JSON 保留豁免项。GitHub action 通过 `allow_rules`（逗号分隔）与 `allow_reason` 成对传入；GitLab 模板对应变量为 `FLEET_GATE_ALLOW_RULES` 和 `FLEET_GATE_ALLOW_REASON`。
- `arch_fitness.py` 可一次检查全部架构规则，或用 `--check` 选单项。例如：

```json
{
  "architecture": {
    "python_imports": {
      "src_roots": ["src"], "acyclic": true,
      "rules": [{"from": "app.core", "forbid": ["app.ui"], "scope": "all"}],
      "facades": [{"package": "app.io", "public_entrypoints": ["app.io.api"]}]
    },
    "layout": {"include_untracked": true, "directories": {
      "src": {"allow_dirs": ["app"], "allow_files": [], "allow_file_globs": ["*.py"]}
    }},
    "docs": {"files": ["README.md"], "relative_links": true,
             "package_area_links": ["src/app"], "backtick_file_refs": {"retired": ["old.py"]}},
    "tombstones": {"absent_paths": ["legacy"], "retired_python_modules": ["app.old"],
                   "pyproject": {"forbidden_scripts": ["old-cli"]}},
    "version_sync": {"version_file": "VERSION", "pyproject": "pyproject.toml",
                     "python_init_files": ["src/app/__init__.py"], "uv_lock": "uv.lock",
                     "package_json": "package.json", "release_notes": "RELEASE-NOTES.md"}
  }
}
```

发布前先写好目标版本的 `## [X.Y.Z]` 标题，再运行 `prepare_release.py X.Y.Z`。它按 SemVer 2.0 校验版本，先核对全部输入，再逐文件原子替换版本字面量；不重排文件，也不发布。用 `--check` 验证一致性。

分片支持多个 `include` 和 `exclude` 模式。没有测试时，`build-only` 的分片数为 0，调用仓仍须执行构建。GitHub 验证作业只在该模式下传 `build_only_ok: "true"`、`reports_path: "-"` 和真实的 `upstream_ok`。不要把构建成功计为用例通过。

## 保留调用者的检查名

- Ruleset 按名匹配的 job 留在业务仓。`Workflow policy` 内调用 `actions/policy-gate@v1`；分片作业使用 `actions/ci-plan@v1` 和 `actions/ci-shard@v1`，最后在原 `verify` 内调用 `actions/ci-verify@v1`。替换底层实现不需要改 Ruleset。
- 不依赖精确 job 名的能力直接调用 `.github/workflows/` 下的 reusable workflow，例如文档审计、规格树、镜像和分支维护。交互式派单使用 `skills/domain-dispatch/SKILL.md`，不把脚本拷入业务仓。
- `@v1` 是兼容主版本入口。保持现有 action 输入、输出及工作流入口；不兼容变更另开主版本。浮动引用会接收后续兼容更新，需要固定复现时选择已验证的具体版本。

[0015](adr/0015-fleet-kit-zero-copy-deterministic-governance.md) 解释为何取消脚本复制；[0016](adr/0016-opt-in-domain-topology-and-write-scope-gate.md) 定义谁能改什么；[0017](adr/0017-zero-copy-ci-sharding-and-preemptive-review-protocol.md) 定义这些改动如何通过回归门禁。
