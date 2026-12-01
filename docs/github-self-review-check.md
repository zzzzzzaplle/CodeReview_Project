# 用本仓库验证真实 PR 审查

## 1. 验证目标

GitHub App 已安装在 `zzzzzzaplle/CodeReview_Project`，因此直接用这个仓库的 PR 验证完整链路：

```text
本仓库 PR → GitHub App → Smee → /webhook/github
            → JobStore → 拉取本仓库的 PR Commit
            → OpenClaw 审查 → GitHub Review API → published
```

本轮只验证真实 Webhook、鉴权、代码拉取、审查和发布链路，不评价当前演示 Prompt 的审查质量。

## 2. 启动本地链路

先在原网关终端按 `Ctrl+C`，再重新启动，确保运行的是最新代码：

```bash
# cd /Users/macbookair/Desktop/CodeBase/CodeReview_Project
PYTHONPATH=pipeline /opt/miniconda3/bin/python3.13 pipeline/webhook_gateway.py
```

另开一个终端启动 Smee：

```bash
cd /Users/macbookair/Desktop/CodeBase/CodeReview_Project
source .env.local
smee --url "$SMEE_WEBHOOK_URL" --path /webhook/github --port 8765
```

看到 `Connected` 即表示转发已就绪。

## 3. 创建测试 PR

为避免影响本地未提交的修改，直接在 GitHub 网页从 `main` 创建测试分支，修改一行 README 或文档，然后向 `main` 提交 PR。

PR 创建后，Smee 终端应出现：

```text
POST http://127.0.0.1:8765/webhook/github - 202
```

## 4. 查看审查任务

查询最新任务：

```bash
sqlite3 artifacts/review_jobs.sqlite3 \
  "SELECT job_id,status,error_stage,error_message
   FROM review_jobs ORDER BY created_at DESC LIMIT 1;"
```

再用查到的 `job_id` 查询完整结果：

```bash
curl http://127.0.0.1:8765/jobs/JOB_ID
```

## 5. 通过标准

- Smee 收到 `pull_request` 事件，网关返回 `202`；
- 任务经过 `received → running → reviewed → published`；
- 查询结果中的仓库、PR 编号和 head SHA 与 GitHub 一致；
- GitHub PR 页面出现 `tutu-codereview[bot]` 的 Review；
- 相同 head SHA 重复投递时不重复审查。

如果任务是 `failed`，先看 `error.stage`：`authenticate_github` 是 App 鉴权，`prepare_repository` 是代码拉取，`run_agent` 是 OpenClaw 执行，`publish_review` 是 GitHub 发布。
