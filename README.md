# huoshan-yinqing — Volcengine 核心技能包快照

本仓库保存了火山引擎官方 Agent Toolkit 核心技能包（`volcengine-core` `v1.9.0`）的云端环境快照，便于在新的云环境或 Antigravity 会话中快速恢复与复用。

## 快照信息

- **上游来源**：`https://github.com/volcengine/volcengine-agent-toolkit`
- **版本**：`1.9.0`（commit `a338a1ecb9008b69411281f0d1705d3326abe2b6`）
- **元数据清单**：见 `snapshot-manifest.json`
- **包含的核心 Skills（6 项）**：
  1. `skills/volcengine-cli` — 火山引擎 CLI (`ve`)、TOS (`ve tosutil`)、方舟 (`ve arkcli`)、TLS (`ve volclog`) 资源与操作指南
  2. `skills/volcengine-troubleshooting` — 火山引擎 OpenAPI / SDK / CLI / 云产品排障手册
  3. `skills/volcengine-knowledge-search` — 火山引擎官方文档检索与全文阅读指南
  4. `skills/volcengine-find-skills` — 火山引擎技能目录查找与按需安装
  5. `skills/volcengine-feedback` — 火山引擎 Agent Toolkit 社区反馈与场景分享
  6. `skills/volcengine-billing-and-cost-management` — 账单、费用分析与账户资金核查

## 兼容性说明

为适配 Antigravity 的 `save_skill` YAML frontmatter 解析规范（要求 `metadata` 为纯字符串键值），本快照移除了其中 5 项技能 `SKILL.md` frontmatter 中嵌套的 `metadata.openclaw` 字段；其余 frontmatter、正文以及全部附带资源（`references/`、`scripts/`、`agents/`）均与官方版本保持完全一致。

## 在新环境中恢复

在 Antigravity 中挂载本仓库后，直接对 `skills/<skill-name>` 目录调用 `save_skill` 即可完成恢复；若需执行在线云操作或文档检索命令，请按 `skills/volcengine-cli/SKILL.md` 安装 `ve` CLI 并完成账号登录。
