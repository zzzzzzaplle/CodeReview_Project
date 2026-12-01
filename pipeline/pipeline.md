# PR 自动代码审查 Pipeline

## 一句话说明

这套 Pipeline 做的事很简单：

> 收到一个 PR 事件，先确认请求可信且值得审查，再把代码改动交给 OpenClaw，最后把审查结果整理成 GitHub 能接受的格式并保存到本地。

它目前不会把评论真正发到 GitHub，只会生成可用于 GitHub PR Review API 的 JSON。

## 三个脚本分别做什么

| 脚本 | 本质作用 |
| --- | --- |
| `trigger_pr_event.py` | 模拟 GitHub 发送 PR Webhook，用来测试整条流程。 |
| `webhook_gateway.py` | 主流程：接收请求、校验、准备审查信息、调用 OpenClaw、读取结果并保存文件。 |
| `diff_mapper.py` | 检查评论行号是否属于本次代码改动，避免 GitHub 因行号不合法而拒绝请求。 |

## 主流程

```text
PR Webhook
    ↓
校验签名、事件类型和 PR 动作
    ↓
读取 git diff、提交记录和 npm test 结果
    ↓
检查当前 head commit 是否已经审查过
    ↓
调用 OpenClaw 审查代码
    ↓
从 OpenClaw 数据库读取主 Agent 和子 Agent 的结果
    ↓
把结果解析成结构化问题列表
    ↓
校验文件和行号
    ↓
生成报告及 GitHub Review JSON
```

### 1. 接收并校验请求

`webhook_gateway.py` 只处理：

- 路径为 `/webhook/github` 的请求；
- HMAC-SHA256 签名正确的请求；
- `X-GitHub-Event` 为 `pull_request` 的事件；
- PR 动作为 `opened`、`synchronize` 或 `reopened` 的事件。

签名错误返回 `401`。不需要处理的事件返回 `200`，但不会启动审查。

### 2. 准备审查所需的信息

网关对 PR 的 base 和 head 执行：

- `git rev-parse`：确认两个版本存在；
- `git log base..head --oneline`：读取这次 PR 包含的提交；
- `git diff --name-only base...head`：读取改动文件；
- `git diff --unified=3 base...head`：读取具体代码差异；
- `npm test`：如果仓库中存在 `package.json`，就运行测试，并保留最多 3000 个字符的输出。

这些信息的作用是给 OpenClaw 一个明确的审查范围，而不是让它猜“要看哪些代码”。

### 3. 避免重复审查

`artifacts/reviewed_commits.json` 记录已经审查过的 head commit SHA。

如果同一个 SHA 已经审查过，流程直接返回 `skipped_duplicate_sha`。请求中带有 `force_rerun` 时可以强制重跑。

注意：当前代码是在读取 Diff、提交记录并运行测试之后才检查重复 SHA，所以重复请求不会调用 OpenClaw，但仍会执行这些本地命令。

### 4. 让 OpenClaw 审查

网关把以下内容写进 Prompt：

- PR 标题和描述；
- base、head 及其 commit SHA；
- 改动文件；
- `npm test` 的结果；
- 需要读取的编码规范和需求文档；
- 审查结果必须遵守的 JSON 格式。

OpenClaw 使用独立会话处理这次请求。主 Agent 会并行启动两个只读子 Agent：

- `Standards`：检查代码规范和代码坏味道；
- `Spec`：检查实现是否符合需求。

主 Agent 汇总两个方向的结果，并在回复末尾输出结构化 JSON。

### 5. 读取并解析审查结果

OpenClaw 返回 HTTP 完成状态后，网关再读取本机 SQLite 数据库，拿到：

- 主 Agent 的最终回复；
- 子 Agent 的会话和工具调用记录。

`parse_structured_findings()` 优先读取回复末尾的 JSON(就是从对话的最新一条开始审查)。如果 JSON 不合法，代码会尝试从普通文本中提取当前示例项目里的两类已知问题。

所以这里有两个不同目的：

- 最终回复用于得到“发现了哪些问题”；
- 会话记录用于证明两个子 Agent 确实执行过。

### 6. 校验评论行号

GitHub 不允许把行内评论随便挂到任意行，只能挂到本次 Diff 的有效位置。

`diff_mapper.py` 从 Unified Diff 中计算每个文件在新版本一侧可评论的行号：

- 文件和行号都有效：生成行内评论；
- 文件不在 Diff 中、行号缺失或行号不在变更块中：把问题放进 PR 汇总正文。

这样做的核心目的，是避免 GitHub API 返回 `422`。

### 7. 保存结果

流程最后生成四个文件：

| 文件 | 内容 |
| --- | --- |
| `github-pr-review-payload.json` | 可交给 GitHub PR Review API 的请求体。 |
| `review-report.md` | 便于人阅读的完整审查报告。 |
| `subagent-evidence.json` | 主 Agent 和子 Agent 的执行信息。 |
| `reviewed_commits.json` | 已审查的 commit SHA，用于去重。 |

文件写入项目的 `artifacts/`，同时也会写入代码中配置的镜像目录。

## `trigger_pr_event.py` 测试了什么

它连续验证四种情况：

1. 正常请求能够完成审查并生成文件；
2. 相同 commit 再次请求时会跳过 OpenClaw；
3. 签名错误时返回 `401`；
4. 审查结果中的行号不属于本次 Diff 时，不生成非法行内评论，而是放入汇总正文。

## 最容易混淆的两点

1. `webhook_gateway.py` 是整个流程的控制者；OpenClaw 只负责判断代码有没有问题。
2. 当前流程只生成 GitHub Review Payload，并没有调用 GitHub API 发布评论。
