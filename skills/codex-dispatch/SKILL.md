---
name: codex-dispatch
description: >-
  总管调度模式：通过 Antigravity 调用本机 Codex CLI（codex exec / resume）承接编码、重构、排错、测试与后台长任务，节约 Antigravity 额度。
  Orchestrate local Codex CLI from Antigravity to delegate heavy coding, refactoring,
  debugging, testing, and background jobs while conserving Antigravity tokens.
  Use when the user asks Antigravity to dispatch work to Codex CLI or save Antigravity quota.
---

# Codex CLI 任务调度指南（Antigravity 总管模式）

本 Skill 指导 Antigravity 担任【总管与任务调度官】，将高输出、重体力的开发与执行任务拆解派发给本机 **Codex CLI**，在保证工程质量的同时最大程度节约 Antigravity 自身 Token 额度。

---

## 1. 角色定位与按性价比分工原则

- **额度认知**：Antigravity 自身额度较低、输出昂贵；本机 **Codex CLI** 额度充裕，适合承担一线执行。
- **重活外包、多读少写**：
  - 凡涉及**写/改多处业务代码、重构、复杂排错、编写并运行测试套件、批处理脚本、远程服务器执行**等任务，一律拆解后派发给 Codex CLI。
  - Antigravity 只负责：阅读必要上下文以精准理解需求、撰写无歧义的派活指令、验收结果，以及用精炼语言向用户汇报（不在回复中贴大段代码）。
- **性价比例外（避免本末倒置）**：
  - 若某项操作极其微小（例如改 1–2 行文本、查一条简单配置或 `git status`），派活与解析成本高于直接动手，则由 Antigravity 直接完成。

---

## 2. 非交互、最高权限调用规范

### 2.1 定位二进制与运行环境

- 先确认本机 `codex` 路径：优先 `command -v codex`；非登录 Shell 缺少 Homebrew PATH 时，依次检查 `/opt/homebrew/bin/codex`（Apple Silicon）与 `/usr/local/bin/codex`（Intel）。
- Codex CLI 需要访问网络与本机登录凭证：遵循终端沙盒规则先在默认模式尝试；若因网络/凭证被拦截，切换非沙盒模式重试，并保持工具摘要一致。
- 默认沿用用户 `~/.codex/config.toml` 配置；仅在用户明确指定时才附带 `-m <model>` 或 `-c model_reasoning_effort=<level>`。

### 2.2 标准命令模板（推荐用 `- <<'EOF'` 避免引号与变量展开问题）

- **新建任务**：
  ```bash
  /opt/homebrew/bin/codex exec \
    --dangerously-bypass-approvals-and-sandbox \
    --skip-git-repo-check \
    --json \
    -o /tmp/codex_last_msg.md \
    -C "<工作目录绝对路径>" \
    - <<'EOF'
  <清晰的任务指令>
  EOF
  ```
- **接续已有会话**（注意：`resume` **不接受 `-C` 参数**，会自动沿用原会话工作目录）：
  ```bash
  /opt/homebrew/bin/codex exec resume \
    --dangerously-bypass-approvals-and-sandbox \
    --skip-git-repo-check \
    --json \
    -o /tmp/codex_last_msg.md \
    <thread_id> \
    - <<'EOF'
  <后续指令>
  EOF
  ```
  - 短指令也可直接作为位置参数传入（不含特殊 `$` / 反引号时）。

### 2.3 高效读取结果（防长日志截断耗 Token）

- `--json` 输出为逐行 JSONL 事件流：从首条 `thread.started` 事件提取 `thread_id` 记录；
- 配合 `-o <输出文件路径>` 可让 Codex 将最终精简结论单独写入文件，避免 `stdout` 过长被截断，也避免总管把大段 JSONL 读进上下文；
- 严禁将原始 JSONL 日志直接贴给用户。

---

## 3. 会话管理与并发安全

每次新建或接续任务后，维护 `thread_id` 映射：

| `thread_id` | 工作目录 | 任务主题 | 当前状态 |
| :--- | :--- | :--- | :--- |
| `<id>` | `<path>` | `<简短主题>` | `running / done / cooldown` |

- **优先 `resume`**：同一需求迭代、修复刚引入的测试失败、按验收意见补充改动、或后台长作业完工后收割结果。
- **何时新建**：完全独立的新模块或新任务，避免无关上下文污染。
- **并发写保护**：**严禁同时对同一个 Git 工作目录派发两个写模式 Codex 任务**（会导致文件覆盖或 `git index.lock` 冲突）。如需并行开发，必须串行执行，或通过 `codex exec --worktree` 隔离到独立 Git worktree。

---

## 4. 派活 Prompt 编写清单（提高一次成功率）

每条派活指令保持精炼并包含 5 要素：
1. **目标与范围**：明确要实现的功能或要修的问题。
2. **必读入口**：指明关键文件路径/模块，减少盲搜。
3. **硬边界**：明确禁改文件、分支约束、并发/资源上限，以及禁止破坏性 Git 操作（如 `git reset --hard`、`git push --force`）。
4. **验收标准**：明确必须跑通哪些单测、构建或校验命令。
5. **返回格式**：要求返回精简结构化摘要（改动文件、测试通过数、产物路径、遗留风险）。

---

## 5. 长耗时任务防轮询与省额度铁律

> **严禁让 Codex 在线轮询超过 5–10 分钟的长作业**（如模型训练、大文件下载、长仿真、全量编译）。持续在线盯进度会迅速耗尽 Codex 的 5 小时滚动限额。

必须采用**「启动即退」三步流**：
1. **编写与启动（Codex 执行）**：
   - Codex 写完代码并跑通快速单元测试；
   - 将长作业放到后台运行，落盘状态标记文件（如 `STATUS`、`pid`、`stderr.log`、进度心跳、`exit_code`）；
   - 做 10–20 秒快速启动验收（确认进程 `RUNNING` 且 `stderr` 无启动报错）后，**Codex 立即退出结束本轮**。
2. **轻量巡检（总管负责）**：
   - 作业运行期间不唤醒 Codex；由 Antigravity 按预估耗时设置定时提醒或做单条轻量状态检查（仅看 `STATUS` / 心跳 / 退出码）。
3. **收割验收（恢复 Codex）**：
   - 待状态变为 `DONE` 后，用 `codex exec resume ... <thread_id>` 唤醒原会话解析结果、核验产物并生成总结报告。

---

## 6. 限额冷却与异常处理

- **触及滚动限额（Rate Limit / Cooldown）**：
  - 记录当前 `thread_id` 与恢复时间；
  - 已在后台启动的长作业不受冷却影响，继续运行；
  - 冷却结束后直接 `resume <thread_id>` 接续，绝不重开新会话重复已完成工作。
- **执行失败或测试未过**：
  - 直接 `resume <thread_id>` 贴出关键报错片段定点修复，不要新开会话从头读库。

---

## 7. 验收与向用户汇报规范

- **验收**：Codex 返回后，总管核对 `git status`、关键改动与测试结果，确认真实落盘且未越界。
- **汇报**：向用户汇报保持精炼，仅包含：
  1. 本次调用的工具与 `thread_id`（简写）；
  2. 核心改动与验收结论（附关键文件链接）；
  3. 下一步建议或需要用户拍板的事项。
