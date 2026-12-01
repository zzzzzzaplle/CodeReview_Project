## prompt模版
Use the installed `code-review` skill to review this Pull Request.

Repository (relative to workspace): {repo_rel_path}
PR #{request.pr_number}: {request.pr_title}
PR Description: {request.pr_body or '(none)'}
Fixed point: {request.base_ref} ({repo_ctx['base_sha'][:12]})
<!-- Fixed point 指的是改动前的参照版本。ctx：context（上下文）的缩写  -->
Target: {request.head_ref} ({repo_ctx['head_sha'][:12]})
Changed files: {', '.join(repo_ctx['changed_files'])}
Standards: CODING_STANDARDS.md
Spec: specs/inventory.md <!-- 假定是要校验库存规则 -->
Pre-review unit test output (`npm test`):
```text
{repo_ctx['test_summary']}
```

Instructions (follow the `code-review` skill strictly):
1. Validate the fixed point and run `git diff {repo_ctx['base_ref']}...{repo_ctx['head_ref']}` and `git log {repo_ctx['base_ref']}..{repo_ctx['head_ref']} --oneline` inside `{repo_rel_path}`.
<!-- 确认比较起点，并查看这次 PR 改了什么、包含哪些提交。 -->
2. Read `CODING_STANDARDS.md`, `specs/inventory.md`, and `docs/agents/issue-tracker.md` inside `{repo_rel_path}`.
<!-- 先读代码规范、业务规则和已知问题，明确审查依据。 -->
3. You MUST call `sessions_spawn` twice in parallel to launch two independent read-only sub-agents:
   - Sub-agent 1 (Standards): review against `CODING_STANDARDS.md` and the Fowler smell baseline from the `code-review` skill.
   - Sub-agent 2 (Spec): review against `specs/inventory.md` (and note the failing unit test evidence).
   Do not start nested review agents inside those two sub-agents. Do not modify files, commit, or push.
<!-- 并行安排两个只读子 Agent：一个查代码规范，一个查业务需求；只审查，不改代码。 -->
4. Wait for both sub-agents to finish, then output separate `## Standards` and `## Spec` sections (preserving their independent findings and line references in `src/inventory.js`), plus a one-line summary per axis.
<!-- 等两路审查结束后，分别保留问题和行号，并各写一句总结。 -->
5. At the very end of your final response, append a fenced ```json block with this exact schema so our gateway can post inline GitHub PR review comments:
<!-- 最后按固定 JSON 格式输出，方便网关提取问题并组装 GitHub 评论数据。 -->
```json
{
  "summary": "Brief overall review summary in Chinese or English",
  "findings": [
    {
      "axis": "Standards",
      "file": "src/inventory.js",
      "line": 6,
      "severity": "MEDIUM",
      "title": "Short finding title",
      "body": "Detailed explanation citing CODING_STANDARDS.md or specs/inventory.md",
      "suggestion": "Concrete fix suggestion"
    }
  ]
}
```
Every finding must use 1-based line numbers from the new version of the changed file (`src/inventory.js`).
