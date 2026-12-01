# Webhook 驱动的 Code Review Agent

## 1. 项目目的

这个项目模拟企业内部的代码审查流程：

> GitHub 产生 PR 事件，企业服务收到通知并准备代码，再让 Coding Agent 审查，最后把结果发布回 PR。

当前仓库已跑通本地 Mock，并已接入 GitHub App 鉴权、代码拉取和 Review 发布。两个入口分别用于本地模拟和真实 PR。

本仓库已是 GitHub App 的安装仓库，最短真实 PR 验证步骤见 [用本仓库验证真实 PR 审查](github-self-review-check.md)。

## 2. 整体设计

两个入口只负责接收方式不同，进入系统后共用同一套审查逻辑。

```text
本地测试脚本                         GitHub
     │                                │
POST /webhook/mock              POST /webhook/github
     │                                │
读取模拟数据和 local_path        验签并读取真实 PR 信息
     │                                │
同步执行，方便本地调试           创建任务并返回 202 Accepted
     └───────────┬────────────────────┘
                 ▼
           统一的 ReviewRequest
                 │
                 ▼
       准备仓库和指定 Commit
                 │
                 ▼
       读取 Diff、运行必要测试
                 │
                 ▼
          调用 OpenClaw 审查
                 │
                 ▼
       解析结果并校验评论行号
                 │
        ┌────────┴────────┐
        ▼                 ▼
  写入 artifacts/    发布 GitHub Review
```

`ReviewRequest` 是系统内部统一使用的审查任务，包含仓库、PR 编号、标题、base/head SHA 和请求来源。仓库准备和结果发布仍会区分 Mock/GitHub，但中间的 `run_review()` 共用同一套逻辑。

### 真实 GitHub 的处理过程

真实流程包含两次独立的 HTTP 请求。

第一次由 GitHub 通知我们的系统：

```text
GitHub
  │ POST /webhook/github，携带 PR 信息
  ▼
Webhook 服务
  │ 校验请求并创建后台任务
  ▼
返回 202 Accepted
```

`202 Accepted` 表示事件已经收到，原来的 HTTP 连接到此结束。

随后后台执行审查，并发起第二次请求：

```text
后台 Worker
  ├─ 拉取代码
  ├─ 运行测试
  ├─ 调用 OpenClaw
  └─ 生成 Review
        │
        │ POST /repos/{owner}/{repo}/pulls/{pr_number}/reviews
        ▼
GitHub 把审查结果显示在 PR 页面
```

因此，审查结果不是返回给原来的 Webhook，而是由系统通过 GitHub API 主动发布。

完整链路如下：

```text
GitHub 发送 Webhook
        ↓
系统返回 202，结束本次连接
        ↓
后台完成审查
        ↓
系统调用 GitHub Review API
        ↓
评论出现在 GitHub PR 中
```

两次请求的方向不同：

1. Webhook：GitHub → 我们的系统
2. 发布 Review：我们的系统 → GitHub

后台任务状态通过下面的接口查询：

`GET /jobs/{job_id}` 

任务状态保存在 SQLite：

```text
received → running → reviewed → published
                           ↘ failed
```

## 3. 两个 Webhook 接口

### `POST /webhook/mock`

这个接口服务于本地开发和自动化测试。

- 接收手工构造的 PR 数据；
- 允许传入任意 `local_path`，降低本地开发难度；
- 直接读取该目录中的 Git 仓库；
- 同步等待审查完成；
- 把结果写入 `artifacts/`。

因为系统会在 `local_path` 中读取文件并运行测试，这个接口只能在开发模式下启用，并限制为本机访问，不能暴露到公网。

### `POST /webhook/github`

这个接口接收真实 GitHub `pull_request` Webhook。

该地址属于本项目的 Webhook 服务，需要配置到 GitHub App 中；实际运行时由 GitHub 调用。`trigger_pr_event.py` 不会用它执行模拟审查，只会发送一次伪造签名，验证该入口能够拒绝非法请求。

- 使用 Webhook Secret 校验 `X-Hub-Signature-256`；
- 只处理需要审查的 PR 动作；
- 从事件中读取仓库、PR 编号以及 base/head SHA；
- 创建后台任务后尽快返回，避免 GitHub 因等待过久而重试；
- 后台任务使用 GitHub App 身份获取代码；
- 审查完成后，通过 GitHub API 发布 PR Review。

真实接口不接受 `local_path`。代码目录由系统根据 GitHub 仓库信息创建，不能由外部请求指定。

## 4. 共用的审查流程

### 1. 防止重复执行

任务先根据“仓库 + PR 编号 + head SHA”检查是否已经处理。同一版本重复通知时，不再运行测试和 Agent。

### 2. 准备准确的代码

- 模拟任务直接使用 `local_path`；
- GitHub 任务使用 GitHub App 的安装令牌拉取仓库；
- 两种任务都使用事件中的 base/head SHA，而不是容易变化的 `HEAD` 或分支名；
- 开始审查前，确认本地 Commit 与任务中的 SHA 一致。

### 3. 准备 Agent 上下文

系统读取本次 PR 的提交记录、变更文件和 Unified Diff。仓库存在 `package.json` 时可以运行 `npm test`，并把结果与项目规范、需求文档一起交给 OpenClaw。

### 4. 执行审查

OpenClaw 在独立会话中执行审查。当前 Prompt 要求两个只读子 Agent 分别检查代码规范和业务需求，主 Agent 再把结果整理成固定 JSON。

### 5. 校验并输出

系统解析 Agent 输出，并用 `diff_mapper.py` 检查评论行号：

- 行号属于本次 Diff：生成行内评论；
- 行号不合法：放入 PR 汇总，避免 GitHub 返回 `422`；
- 模拟任务保存本地文件；
- GitHub 任务通过 API 发布 Review，并记录发布结果。

## 5. 当前代码与目标架构的差距

当前代码已完成入口、任务状态和共用审查流程的分层，但真实 GitHub 操作尚未接入：

- `trigger_pr_event.py` 构造假 PR，并在请求里传入 `local_path`；
- `webhook_gateway.py` 已拆分 `/webhook/mock` 和 `/webhook/github`；
- Mock 入口仍会同步等待 OpenClaw 完成；
- GitHub 入口已实现验签、任务落库、线程池调度和 `202` 响应；
- `GET /jobs/{job_id}` 已可查询状态、结果或错误；
- GitHub App JWT、Installation Token、PR ref 拉取和 base/head SHA 校验已接入后台任务；
- GitHub 任务审查成功后会调用 Review API，成功时进入 `published`；
- Review API 失败时会保存 `publish_review` 阶段的错误；
- `JobStore` 已按“仓库 + PR 编号 + head SHA”去重，并在运行测试和 Agent 前执行；
- 两个入口已经把 Payload 转换成统一的 `ReviewRequest`；
- Mock 已通过独立的 `run_review()` 执行审查并返回 `ReviewResult`；
- `webhook_gateway.py` 仍暂时负责 OpenClaw 会话证据读取和本地产物保存；
- `review_errors.py` 的统一异常已用于 HTTP 错误响应和 JobStore 失败记录；
- `reviewed_commits.json` 已退出运行链路，SQLite 是唯一的任务状态来源。

第一版重构按以下顺序进行：

1. 已完成：定义 `ReviewRequest`、`ReviewFinding`、`ReviewResult` 和统一异常；
2. 已完成：独立实现 SQLite `JobStore`；
3. 已完成：把模拟入口改为 `/webhook/mock`，真实入口保留 `/webhook/github`；
4. 已完成：让两个入口都创建并校验统一的 `ReviewRequest`；
5. 已完成：把 `run_review()` 从 HTTP 处理代码中分离出来，并返回 `ReviewResult`；
6. 已完成：接入 `JobStore`，让真实入口创建后台任务，模拟入口继续同步执行；
7. 已完成：GitHub App 鉴权、指定 Commit 拉取和 Review 发布。

## 6. 可扩展方向

这个项目只用于验证架构思路，下面列出的内容表示“如果需要，可以怎样扩展”，不是项目后续必须完成的生产路线图。

| 能力 | 当前验证方案 | 可扩展为 |
| --- | --- | --- |
| 后台任务 | 进程内线程池 | Redis 或消息队列 |
| 任务状态 | SQLite | PostgreSQL 等数据库 |
| 代码目录 | 临时目录 | 仓库缓存加独立 Worktree |
| 测试环境 | 本机受限进程 | 容器或企业沙箱 |
| 审查平台 | GitHub | GitLab 或企业内部代码平台 |
| 审查执行器 | OpenClaw | 其他 Agent Runtime |

如果继续验证更复杂的场景，只需要替换对应模块，不改变“接收事件 → 准备代码 → Agent 审查 → 校验结果 → 发布评论”这条主流程。

### 可展开细节

- GitHub App 权限与安装令牌获取；
- SQLite 任务表字段与状态变化；
- 后台任务的状态和重试规则；
- 临时仓库的创建、清理与并发隔离；
- GitHub Review API 的请求与失败处理。
