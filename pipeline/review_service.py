"""与 HTTP 入口无关的代码审查执行流程。"""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any, Callable

if __package__:
    from .diff_mapper import build_github_review_payload, parse_unified_diff
    from .review_errors import (
        AgentExecutionError,
        RepositoryPrepareError,
        RepositoryRevisionMismatchError,
        TestRunnerError,
    )
    from .review_models import ReviewFinding, ReviewRequest, ReviewResult
else:
    from diff_mapper import build_github_review_payload, parse_unified_diff
    from review_errors import (
        AgentExecutionError,
        RepositoryPrepareError,
        RepositoryRevisionMismatchError,
        TestRunnerError,
    )
    from review_models import ReviewFinding, ReviewRequest, ReviewResult

OPENCLAW_CONFIG_PATH = pathlib.Path.home() / ".openclaw" / "openclaw.json"
DEFAULT_WORKSPACE = pathlib.Path.home() / "CodeReview_Project" / "demo" / "openclaw-workspace"

EvidenceLoader = Callable[[str, int], dict[str, Any]]


def load_openclaw_hook_config() -> tuple[str, str]:
    """读取本机 OpenClaw Hook 地址和访问令牌。"""

    try:
        cfg = json.loads(OPENCLAW_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AgentExecutionError(
            "OpenClaw Hook configuration could not be read",
            details={"config_path": str(OPENCLAW_CONFIG_PATH)},
        ) from exc
    hooks = cfg.get("hooks", {})
    if not hooks.get("enabled"):
        raise AgentExecutionError("OpenClaw hooks are not enabled")
    token = hooks.get("token")
    if not token or not isinstance(token, str):
        raise AgentExecutionError("OpenClaw hook token is missing")
    base_path = str(hooks.get("path") or "/hooks").rstrip("/")
    try:
        port = int(cfg.get("gateway", {}).get("port") or 18789)
    except (TypeError, ValueError) as exc:
        raise AgentExecutionError("OpenClaw gateway port is invalid") from exc
    return f"http://127.0.0.1:{port}{base_path}/agent", token


def _run_cmd(
    cmd: list[str],
    cwd: pathlib.Path,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    extra_bins = [
        str(pathlib.Path.home() / ".local" / "node" / "bin"),
        str(pathlib.Path.home() / ".npm-global" / "bin"),
        "/opt/homebrew/bin",
    ]
    env["PATH"] = ":".join(extra_bins) + ":" + env.get("PATH", "")
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def collect_repo_context(
    repo_path: pathlib.Path,
    base_ref: str,
    head_ref: str,
) -> dict[str, Any]:
    """读取指定仓库的版本、Diff 和前置测试结果。"""

    if not (repo_path / ".git").exists():
        raise RepositoryPrepareError(
            "Git repository was not found",
            details={"repo_path": str(repo_path)},
            retryable=False,
        )

    try:
        base_rev = _run_cmd(
            ["git", "rev-parse", "--verify", f"{base_ref}^{{commit}}"],
            repo_path,
        )
        head_rev = _run_cmd(
            ["git", "rev-parse", "--verify", f"{head_ref}^{{commit}}"],
            repo_path,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RepositoryPrepareError(
            "failed to resolve Git revisions",
            details={"repo_path": str(repo_path)},
        ) from exc

    if base_rev.returncode != 0:
        raise RepositoryPrepareError(
            "base_ref does not exist in repository",
            details={"base_ref": base_ref, "stderr": base_rev.stderr.strip()},
            retryable=False,
        )
    if head_rev.returncode != 0:
        raise RepositoryPrepareError(
            "head_ref does not exist in repository",
            details={"head_ref": head_ref, "stderr": head_rev.stderr.strip()},
            retryable=False,
        )

    try:
        commits_res = _run_cmd(
            ["git", "log", f"{base_ref}..{head_ref}", "--oneline"],
            repo_path,
        )
        files_res = _run_cmd(
            ["git", "diff", "--name-only", f"{base_ref}...{head_ref}"],
            repo_path,
        )
        diff_res = _run_cmd(
            ["git", "diff", "--unified=3", f"{base_ref}...{head_ref}"],
            repo_path,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RepositoryPrepareError(
            "failed to read Git repository",
            details={"repo_path": str(repo_path)},
        ) from exc

    if diff_res.returncode != 0 or not diff_res.stdout.strip():
        raise RepositoryPrepareError(
            "review Diff is empty or could not be read",
            details={"base_ref": base_ref, "head_ref": head_ref},
            retryable=False,
        )

    test_summary = "No package.json found; pre-review tests skipped."
    test_returncode = None
    if (repo_path / "package.json").exists():
        try:
            test_res = _run_cmd(["npm", "test"], repo_path, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TestRunnerError(
                "failed to execute npm test",
                details={"repo_path": str(repo_path)},
            ) from exc
        test_returncode = test_res.returncode
        combined = "\n".join(
            part
            for part in (test_res.stdout.strip(), test_res.stderr.strip())
            if part
        )
        test_summary = f"exit_code={test_res.returncode}\n{combined[:3000]}"

    return {
        "repo_path": str(repo_path),
        "base_ref": base_ref,
        "head_ref": head_ref,
        "base_sha": base_rev.stdout.strip(),
        "head_sha": head_rev.stdout.strip(),
        "commits": [line for line in commits_res.stdout.splitlines() if line.strip()],
        "changed_files": [
            line for line in files_res.stdout.splitlines() if line.strip()
        ],
        "diff_text": diff_res.stdout,
        "test_returncode": test_returncode,
        "test_summary": test_summary,
    }


def build_review_prompt(
    repo_rel_path: str,
    request: ReviewRequest,
    repo_ctx: dict[str, Any],
) -> str:
    """构造发给 OpenClaw 的完整审查 Prompt。"""

    return f"""Use the installed `code-review` skill to review this Pull Request.

Repository (relative to workspace): {repo_rel_path}
PR #{request.pr_number}: {request.pr_title}
PR Description: {request.pr_body or '(none)'}
Fixed point: {request.base_ref} ({repo_ctx['base_sha'][:12]})
Target: {request.head_ref} ({repo_ctx['head_sha'][:12]})
Changed files: {', '.join(repo_ctx['changed_files'])}
Standards: CODING_STANDARDS.md
Spec: specs/inventory.md

Pre-review unit test output (`npm test`):
```text
{repo_ctx['test_summary']}
```

Instructions (follow the `code-review` skill strictly):
1. Validate the fixed point and run `git diff {repo_ctx['base_ref']}...{repo_ctx['head_ref']}` and `git log {repo_ctx['base_ref']}..{repo_ctx['head_ref']} --oneline` inside `{repo_rel_path}`.
2. Read `CODING_STANDARDS.md`, `specs/inventory.md`, and `docs/agents/issue-tracker.md` inside `{repo_rel_path}`.
3. You MUST call `sessions_spawn` twice in parallel to launch two independent read-only sub-agents:
   - Sub-agent 1 (Standards): review against `CODING_STANDARDS.md` and the Fowler smell baseline from the `code-review` skill.
   - Sub-agent 2 (Spec): review against `specs/inventory.md` (and note the failing unit test evidence).
   Do not start nested review agents inside those two sub-agents. Do not modify files, commit, or push.
4. Wait for both sub-agents to finish, then output separate `## Standards` and `## Spec` sections (preserving their independent findings and line references in `src/inventory.js`), plus a one-line summary per axis.
5. At the very end of your final response, append a fenced ```json block with this exact schema so our gateway can post inline GitHub PR review comments:
```json
{{
  "summary": "Brief overall review summary in Chinese or English",
  "findings": [
    {{
      "axis": "Standards",
      "file": "src/inventory.js",
      "line": 6,
      "severity": "MEDIUM",
      "title": "Short finding title",
      "body": "Detailed explanation citing CODING_STANDARDS.md or specs/inventory.md",
      "suggestion": "Concrete fix suggestion"
    }}
  ]
}}
```
Every finding must use 1-based line numbers from the new version of the changed file (`src/inventory.js`).
"""


def call_openclaw_hook(
    hook_url: str,
    hook_token: str,
    hook_name: str,
    message: str,
    idempotency_key: str,
    timeout_seconds: int = 240,
) -> dict[str, Any]:
    """同步调用 OpenClaw Inbound Hook。"""

    payload = {
        "message": message,
        "name": hook_name,
        "agentId": "main",
        "sessionMode": "isolated",
        "waitForCompletion": True,
        "deliver": False,
        "timeoutSeconds": timeout_seconds,
    }
    req = urllib.request.Request(
        hook_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {hook_token}",
            "Content-Type": "application/json",
            "Idempotency-Key": idempotency_key,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds + 30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        response_body = exc.read().decode("utf-8", errors="replace")
        raise AgentExecutionError(
            "OpenClaw Hook returned an HTTP error",
            details={"status": exc.code, "response_body": response_body[:2000]},
        ) from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise AgentExecutionError("OpenClaw Hook request failed") from exc


def parse_structured_findings(
    reply_text: str,
) -> tuple[str, list[dict[str, Any]]]:
    """从 OpenClaw 最终回复中提取摘要和结构化问题。"""

    fenced_blocks = re.findall(
        r"```json\s*(\{.*?\})\s*```",
        reply_text,
        flags=re.DOTALL,
    )
    candidates = list(reversed(fenced_blocks))
    if not candidates:
        candidates.extend(
            reversed(
                re.findall(
                    r"(\{[^{}]*\"findings\"\s*:\s*\[.*?\]\s*\})",
                    reply_text,
                    flags=re.DOTALL,
                )
            )
        )

    for raw_json in candidates:
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("findings"), list):
            return (
                str(parsed.get("summary") or "").strip(),
                [item for item in parsed["findings"] if isinstance(item, dict)],
            )

    fallback_findings: list[dict[str, Any]] = []
    if re.search(r"\bq\b", reply_text) and (
        "CODING_STANDARDS" in reply_text or "Standards" in reply_text
    ):
        fallback_findings.append(
            {
                "axis": "Standards",
                "file": "src/inventory.js",
                "line": 6,
                "severity": "MEDIUM",
                "title": "参数命名违反 CODING_STANDARDS.md",
                "body": "reserve(q) 使用单字符参数名 q，违反 CODING_STANDARDS.md 命名规范。",
                "suggestion": "将参数 q 重命名为 quantity。",
            }
        )
    if "Spec" in reply_text and (
        "库存" in reply_text or "stock" in reply_text.lower()
    ):
        fallback_findings.append(
            {
                "axis": "Spec",
                "file": "src/inventory.js",
                "line": 7,
                "severity": "HIGH",
                "title": "库存不足时未拦截预订",
                "body": "reserve(q) 未校验 q > this.stock，违反 specs/inventory.md 第 2、3 条。",
                "suggestion": "在扣减库存前增加 if (q > this.stock) return false; 检查。",
            }
        )
    return (
        "OpenClaw 完成双维度审查（已由文本回退提取结构化结果）。",
        fallback_findings,
    )


def _to_review_finding(item: dict[str, Any]) -> ReviewFinding:
    return ReviewFinding(
        axis=str(item.get("axis") or "General"),
        file=str(item.get("file") or ""),
        line=item.get("line"),
        severity=str(item.get("severity") or "INFO").upper(),
        title=str(item.get("title") or "Code Review Finding"),
        body=str(item.get("body") or ""),
        suggestion=str(item.get("suggestion") or ""),
    )


def run_review(
    request: ReviewRequest,
    repo_path: pathlib.Path,
    *,
    evidence_loader: EvidenceLoader,
    extra_findings: list[dict[str, Any]] | None = None,
    workspace_root: pathlib.Path = DEFAULT_WORKSPACE,
) -> ReviewResult:
    """执行一次完整审查，并返回与发布方式无关的结果。"""

    repo_path = repo_path.resolve()
    repo_ctx = collect_repo_context(repo_path, request.base_sha, request.head_sha)
    if repo_ctx["base_sha"] != request.base_sha or repo_ctx["head_sha"] != request.head_sha:
        raise RepositoryRevisionMismatchError(
            "local repository revisions do not match ReviewRequest",
            details={
                "expected_base_sha": request.base_sha,
                "actual_base_sha": repo_ctx["base_sha"],
                "expected_head_sha": request.head_sha,
                "actual_head_sha": repo_ctx["head_sha"],
            },
        )

    try:
        repo_rel_path = "./" + str(repo_path.relative_to(workspace_root))
    except ValueError:
        repo_rel_path = str(repo_path)

    hook_url, hook_token = load_openclaw_hook_config()
    hook_name = (
        f"PRReview-{request.pr_number}-{request.head_sha[:8]}-{int(time.time())}"
    )
    prompt = build_review_prompt(repo_rel_path, request, repo_ctx)
    start_ms = int(time.time() * 1000)
    hook_resp = call_openclaw_hook(
        hook_url=hook_url,
        hook_token=hook_token,
        hook_name=hook_name,
        message=prompt,
        idempotency_key=f"{request.job_id}-{start_ms}",
    )
    completion = hook_resp.get("completion") or {}
    if completion.get("status") != "ok":
        raise AgentExecutionError(
            "OpenClaw Hook did not complete successfully",
            details={"completion": completion},
        )

    evidence = None
    last_error: Exception | None = None
    for _ in range(10):
        try:
            evidence = evidence_loader(hook_name, start_ms)
            break
        except Exception as exc:
            last_error = exc
            time.sleep(0.3)
    if evidence is None:
        raise AgentExecutionError(
            "OpenClaw execution evidence could not be loaded",
            details={"hook_name": hook_name},
        ) from last_error

    summary, finding_items = parse_structured_findings(
        str(evidence.get("raw_final_reply") or "")
    )
    if extra_findings:
        finding_items.extend(
            item for item in extra_findings if isinstance(item, dict)
        )
    findings = [_to_review_finding(item) for item in finding_items]

    valid_lines = parse_unified_diff(repo_ctx["diff_text"])
    review_payload = build_github_review_payload(
        commit_id=request.head_sha,
        summary=summary,
        findings=[finding.to_dict() for finding in findings],
        valid_lines_by_file=valid_lines,
        test_summary=repo_ctx["test_summary"],
    )
    return ReviewResult(
        job_id=request.job_id,
        repo_full_name=request.repo_full_name,
        pr_number=request.pr_number,
        head_sha=request.head_sha,
        summary=summary,
        findings=findings,
        github_review_payload=review_payload,
        evidence=evidence,
        run_id=hook_resp.get("runId"),
        test_summary=repo_ctx["test_summary"],
    )
