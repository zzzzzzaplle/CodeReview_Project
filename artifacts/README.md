# 运行产物

`webhook_gateway.save_artifacts()` 保存三个审查产物：

- `github-pr-review-payload.json`：准备发布给 GitHub 的 Review Payload；
- `subagent-evidence.json`：主 Agent 和子 Agent 的执行证据；
- `review-report.md`：人可直接阅读的审查报告。

`review_jobs.sqlite3` 由 `JobStore` 管理，保存任务状态、去重键、结果和错误。旧的 `reviewed_commits.json` 已不再使用。
