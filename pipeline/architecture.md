# 第一版代码结构

这个项目用于验证 Webhook 驱动 Code Review Agent 的架构思路。第一版把 HTTP 接入、任务状态、共用审查逻辑和 GitHub 操作分开，后台任务使用线程池执行，状态存入 SQLite。

```text
pipeline/
├── architecture.md       # 本文档
├── prompt_template.md    # OpenClaw 实际使用的 Prompt
├── webhook_gateway.py    # 已拆分 Mock/GitHub HTTP 入口
├── review_models.py      # 已完成：ReviewRequest、ReviewFinding、ReviewResult
├── review_errors.py      # 已完成：各阶段共用的异常类型
├── runtime_config.py     # 读取 .env.local，并允许系统环境覆盖
├── job_store.py          # 已完成：使用 SQLite 保存任务状态
├── review_service.py     # 已完成：准备仓库并执行共用审查流程
├── github_client.py      # 已完成 App 鉴权、Commit 检出和 Review 发布
├── diff_mapper.py        # 校验 GitHub 评论行号
└── trigger_pr_event.py   # 构造 Mock 请求并测试完整流程
```

## 每个文件负责什么

### `webhook_gateway.py`

已经拆分 `/webhook/mock` 和 `/webhook/github`，并分别把两种 Payload 转换成统一的 `ReviewRequest`。Mock 入口同步调用 `run_review()`；GitHub 入口验签、创建任务后返回 `202`，再由线程池处理。`GET /jobs/{job_id}` 用于查询任务状态。

GitHub 后台任务已会调用 `github_client.py` 准备仓库，成功后执行 `run_review()`，再把 Review 发布回 GitHub，任务最终记录为 `published`。配置、鉴权、拉取、审查或发布失败时会记录具体阶段。OpenClaw 会话证据读取暂时仍在该文件中。

### `review_models.py`

保存两个入口共用的数据结构：

- `ReviewRequest`：描述要审查哪个仓库、PR 和 Commit；
- `ReviewFinding`：描述 Agent 发现的一条代码问题；
- `ReviewResult`：保存审查摘要、问题列表、GitHub Payload 和执行证据。

`ReviewRequest` 创建时会检查 Mock/GitHub 各自必需和禁止出现的字段，并提供由仓库、PR 编号和 head SHA 组成的去重键。

两个 HTTP 入口都使用该模型：Mock 把它交给 `run_review()`；GitHub 入口用它验证真实 Payload。`ReviewResult` 现在还会保存 OpenClaw Run ID 和前置测试摘要，供报告和 JobStore 使用。

### `review_errors.py`

统一定义请求校验、仓库准备、Agent 执行、结果发布和任务存储阶段的异常。每个异常都包含错误代码、发生阶段和是否可以重试，并可转换成适合 SQLite 保存的字典。

### `job_store.py`

使用 SQLite 保存任务状态、去重键、审查结果、错误信息和执行次数；不保存完整代码仓库。任务状态支持 `received → running → reviewed → published`，执行中也可以转为 `failed`。

`JobStore` 已接入两个 HTTP 入口，负责创建任务、去重、状态变化、结果和错误保存。`reviewed_commits.json` 已退出运行链路，SQLite 是唯一的任务状态来源。

### `review_service.py`

提供 `run_review()`，负责确认 Commit、获取 Diff、运行测试、调用 OpenClaw、解析结果和校验评论行号，最终返回 `ReviewResult`。它不处理 HTTP，也不决定结果发布到哪里。

### `github_client.py`

已封装 GitHub App JWT、单仓库 Installation Token、PR ref 拉取、base/head SHA 校验、隔离检出、清理和 GitHub Review API 发布。私钥和短期令牌不写入 SQLite，发布前会移除 `_mapping_stats` 等本地字段并再次校验 head SHA。

运行时会自动读取被 Git 忽略的 `.env.local`，系统环境变量优先级更高。项目根目录只有一个 `*.private-key.pem` 时会直接读取；存在多个时才需要 `GITHUB_APP_PRIVATE_KEY_PATH`。检出目录默认位于 OpenClaw workspace 内，可用 `GITHUB_WORKSPACE_ROOT` 和 `GITHUB_CHECKOUT_ROOT` 调整。

### `diff_mapper.py`

计算本次 Diff 中允许评论的行号。合法问题生成行内评论，越界问题放入 PR 汇总。

### `trigger_pr_event.py`

当前用于构造本地 PR 事件并验证完整流程；拆分入口后改为调用 `/webhook/mock`。

## 两个入口怎样共用审查代码

```text
/webhook/mock
    └─ 创建 ReviewRequest
       └─ JobStore 创建任务并去重
          └─ 同步调用 run_review()
             └─ 保存结果并写入 artifacts/

/webhook/github
    └─ 创建 ReviewRequest
       └─ JobStore 落库并提交后台任务
          ├─ 立即返回 202 + job_id
          └─ 后台调用 run_review()
             └─ github_client 发布 Review

GET /jobs/{job_id}
    └─ 从 JobStore 返回状态、结果或错误
```

第一版在 `webhook_gateway.py` 中使用线程池执行后台任务，并由 SQLite 保存任务状态。如果需要验证更复杂的场景，可将它们扩展为 Redis、消息队列或其他数据库，而不改变 `ReviewRequest` 和 `run_review()`。
