# Webhook 驱动的 Code Review Agent

## 1. 项目目的

这个项目模拟企业内部的代码审查流程：

> GitHub 产生 PR 事件，企业服务收到通知并准备代码，再让 Coding Agent 审查，最后把结果发布回 PR。

当前仓库已经跑通本地demo，但还没有连接真实 GitHub。暂时是两个入口：一个用于本地模拟，一个用于真实 PR。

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

`ReviewRequest` 是系统内部统一使用的审查任务，至少包含仓库、PR 编号、标题、base/head SHA 和请求来源。后面的代码不需要知道任务来自模拟接口还是真实 GitHub。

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

如果还需要查看后台任务状态，可以另外提供：

`GET /jobs/{job_id}` 
<!-- 如果设计这个功能很麻烦就暂不考虑 -->

或者把状态记录在数据库：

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

当前代码仍是本地验证版：

- `trigger_pr_event.py` 构造假 PR，并在请求里传入 `local_path`；
- `webhook_gateway.py` 只有一个 `/webhook/github`，同时承担接收、审查和保存结果；
- 请求会同步等待 OpenClaw 完成；
- 结果只写入本地，还没有使用 GitHub App 发布评论；
- 去重只使用 head SHA，并且发生在读取 Diff 和运行测试之后。

第一版重构按以下顺序进行：

1. 把模拟入口改为 `/webhook/mock`，真实入口保留 `/webhook/github`；
2. 两个入口都转换成统一的 `ReviewRequest`；
3. 把共用审查逻辑从 HTTP 处理代码中分离出来；
4. 让真实入口创建后台任务，模拟入口继续同步执行；
5. 增加 GitHub App 鉴权、代码拉取和 Review 发布；
6. 把去重状态和任务状态保存到可靠的数据库。

## 6. 后续怎样扩展

第一版可以先使用进程内任务队列和临时工作目录，但代码边界要允许替换：

| 能力 | 第一版 | 后续可替换为 |
| --- | --- | --- |
| 后台任务 | 进程内队列 | Redis、消息队列或企业任务平台 |
| 任务状态 | SQLite | PostgreSQL 或企业数据库 |
| 代码目录 | 临时目录 | 仓库缓存加独立 Worktree |
| 测试环境 | 本机受限进程 | 容器或企业沙箱 |
| 审查平台 | GitHub | GitLab 或企业内部代码平台 |
| 审查执行器 | OpenClaw | 其他 Agent Runtime |

扩展时只替换对应模块，不改变“接收事件 → 准备代码 → Agent 审查 → 校验结果 → 发布评论”这条主流程。

### 可展开细节

- GitHub App 权限与安装令牌获取；
- `ReviewRequest` 字段定义；
- 后台任务的状态和重试规则；
- 临时仓库的创建、清理与并发隔离；
- GitHub Review API 的请求与失败处理。
