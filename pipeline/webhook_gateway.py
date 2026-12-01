"""OpenClaw 自动代码审查 Webhook 中转网关。

Mock 入口同步执行审查；GitHub 入口验签、落库后立即返回 202，
再由线程池处理后台任务。两个入口共用 ReviewRequest、JobStore 和
review_service.run_review。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import pathlib
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import zstandard

PIPELINE_DIR = pathlib.Path(__file__).resolve().parent
PROJECT_ROOT = PIPELINE_DIR.parent
if str(PIPELINE_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINE_DIR))

from job_store import DEFAULT_JOB_DB_PATH, JobRecord, JobStore
from github_client import GitHubAppClient, PreparedRepository
from review_errors import (
    InvalidReviewRequestError,
    JobDispatchError,
    ReviewPipelineError,
)
from review_models import ReviewRequest, ReviewResult
from review_service import DEFAULT_WORKSPACE, collect_repo_context, run_review
from runtime_config import load_runtime_config

AGENT_SQLITE_PATH = pathlib.Path.home() / ".openclaw" / "agents" / "main" / "agent" / "openclaw-agent.sqlite"
STATE_SQLITE_PATH = pathlib.Path.home() / ".openclaw" / "state" / "openclaw.sqlite"
DEFAULT_REPO_PATH = DEFAULT_WORKSPACE / "review-case"

PRIMARY_ARTIFACTS_DIR = PROJECT_ROOT / "artifacts"
MIRROR_ARTIFACTS_DIR = pathlib.Path.home() / "CodeReview_Project" / "artifacts"

DEFAULT_WEBHOOK_SECRET = "local_demo_webhook_secret_2026"


def get_webhook_secret() -> str:
    return load_runtime_config().get("WEBHOOK_SECRET", DEFAULT_WEBHOOK_SECRET)


def verify_github_signature(raw_body: bytes, signature_header: str | None, secret: str) -> bool:
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature_header, expected)


def _require_payload_object(payload: dict[str, Any], field_name: str) -> dict[str, Any]:
    value = payload.get(field_name)
    if not isinstance(value, dict):
        raise InvalidReviewRequestError(
            f"{field_name} must be an object",
            details={"field": field_name},
        )
    return value


def build_mock_review_request(
    payload: dict[str, Any],
    *,
    job_id: str | None = None,
) -> ReviewRequest:
    """把本地模拟 Payload 转换成统一的审查请求。"""

    repository = _require_payload_object(payload, "repository")
    pull_request = _require_payload_object(payload, "pull_request")
    base = _require_payload_object(pull_request, "base")
    head = _require_payload_object(pull_request, "head")
    pr_body = pull_request.get("body")

    return ReviewRequest(
        job_id=job_id or f"mock-{uuid4().hex}",
        source="mock",
        repo_full_name=repository.get("full_name"),
        pr_number=pull_request.get("number") or payload.get("number"),
        pr_title=pull_request.get("title"),
        pr_body="" if pr_body is None else pr_body,
        action=payload.get("action"),
        base_ref=base.get("ref"),
        base_sha=base.get("sha"),
        head_ref=head.get("ref"),
        head_sha=head.get("sha"),
        local_path=repository.get("local_path"),
        force_rerun=payload.get("force_rerun", False),
    )


def build_github_review_request(
    payload: dict[str, Any],
    github_delivery_id: str | None,
    *,
    job_id: str | None = None,
) -> ReviewRequest:
    """把真实 GitHub Pull Request Payload 转换成统一的审查请求。"""

    repository = _require_payload_object(payload, "repository")
    if "local_path" in repository:
        raise InvalidReviewRequestError(
            "github request must not contain local_path",
            details={"field": "repository.local_path"},
        )

    pull_request = _require_payload_object(payload, "pull_request")
    installation = _require_payload_object(payload, "installation")
    base = _require_payload_object(pull_request, "base")
    head = _require_payload_object(pull_request, "head")
    pr_body = pull_request.get("body")

    return ReviewRequest(
        job_id=job_id or f"github-{uuid4().hex}",
        source="github",
        repo_full_name=repository.get("full_name"),
        pr_number=pull_request.get("number") or payload.get("number"),
        pr_title=pull_request.get("title"),
        pr_body="" if pr_body is None else pr_body,
        action=payload.get("action"),
        base_ref=base.get("ref"),
        base_sha=base.get("sha"),
        head_ref=head.get("ref"),
        head_sha=head.get("sha"),
        github_installation_id=installation.get("id"),
        github_delivery_id=github_delivery_id,
    )


def _decode_transcript_row(event_json: str | None, event_zstd: bytes | None) -> dict[str, Any] | None:
    raw: str | None = None
    if event_json: #OpenClaw 短的聊天记录直接存纯文字
        raw = event_json
    elif event_zstd: #长记录会塞进 Zstandard 真空压缩袋
        dctx = zstandard.ZstdDecompressor()
        raw = dctx.decompress(event_zstd).decode("utf-8")
    if not raw:
        return None
    try:
        return json.loads(raw) #json.loads 变回 Python 字典
    except json.JSONDecodeError:
        return None


def _extract_session_transcript(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT seq, event_json, event_zstd FROM transcript_events WHERE session_id=? ORDER BY seq",
        (session_id,),#从SQLite文件里面抓出来
    ).fetchall()

    tool_calls: list[dict[str, Any]] = [] #记录ai动了那些工具
    assistant_texts: list[str] = [] #ai说的话
    usage_total: dict[str, Any] = {}
    errors: list[str] = []

    for seq, ej, ez in rows:
        evt = _decode_transcript_row(ej, ez)
        if not evt or evt.get("type") != "message":
            continue
        msg = evt.get("message") or {}
        if msg.get("role") != "assistant": #筛选role为ai的发言
            continue
        if msg.get("errorMessage"):
            errors.append(str(msg.get("errorMessage")))
        if isinstance(msg.get("usage"), dict):
            usage_total = msg["usage"]
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype in ("toolCall", "tool_use"):
                    tool_calls.append(
                        {
                            "seq": seq,
                            "id": block.get("id"),
                            "name": block.get("name"),
                            "arguments": block.get("arguments") or block.get("input"),
                        }
                    )
                elif btype == "text" and isinstance(block.get("text"), str):
                    assistant_texts.append(block["text"])
        elif isinstance(content, str) and content.strip():
            assistant_texts.append(content)

    final_text = assistant_texts[-1] if assistant_texts else ""
    return {
        "session_id": session_id,
        "event_count": len(rows),
        "tool_calls": tool_calls,
        "final_text": final_text,
        "all_assistant_texts": assistant_texts,
        "usage": usage_total,
        "errors": errors,
    }

#从 OpenClaw SQLite 数据库提取主会话与子 Agent 会话的执行记录
def collect_openclaw_run_evidence(hook_name: str, min_created_at_ms: int) -> dict[str, Any]:
    """从 SQLite 中定位本次隔离 Webhook 主会话及其派生的所有子 Agent 会话。"""
    agent_conn = sqlite3.connect(f"file:{AGENT_SQLITE_PATH}?mode=ro", uri=True) #mode=ro是read only模式,文件里面有会话窗口+事件
    state_conn = sqlite3.connect(f"file:{STATE_SQLITE_PATH}?mode=ro", uri=True)#平台级状态 含subagent的运行记录
    try:
        candidates = agent_conn.execute( #先在agent库里面找那个是本次 webhook的主会话
            """
            SELECT session_id, session_key, status, model_provider, model, started_at, ended_at
            FROM session_windows
            WHERE hook_external_content_source = 'webhook'
              AND created_at >= ?
            ORDER BY created_at DESC
            LIMIT 10
            """,
            (min_created_at_ms - 10_000,),
        ).fetchall()

        matched_window = None
        main_transcript: dict[str, Any] | None = None
        marker = f"Task: {hook_name}" #这里用于匹配hook name

        for row in candidates:
            sid = row[0]
            trows = agent_conn.execute(
                "SELECT event_json, event_zstd FROM transcript_events WHERE session_id=? ORDER BY seq LIMIT 12",
                (sid,),
            ).fetchall()
            found_marker = False
            for ej, ez in trows:
                evt = _decode_transcript_row(ej, ez)
                if not evt:
                    continue
                if marker in json.dumps(evt, ensure_ascii=False):
                    found_marker = True
                    break
            if found_marker:
                matched_window = row
                main_transcript = _extract_session_transcript(agent_conn, sid)
                break

        if matched_window is None or main_transcript is None:
            raise RuntimeError(f"Could not locate OpenClaw webhook session for Task '{hook_name}'")

        main_session_id, main_session_key, main_status, provider, model, started_at, ended_at = matched_window
        base_session_key = main_session_key.split(":run:")[0]
        key_candidates = list({main_session_key, base_session_key})
        placeholders = ",".join("?" for _ in key_candidates)

        # 从 state 数据库和 agent 数据库中定位派生的子 Agent 运行记录。
        subagent_rows = state_conn.execute( #state里面记录的是“谁让谁做事情”
            f"""
            SELECT run_id, child_session_key, controller_session_key, requester_session_key, created_at, payload_json
            FROM subagent_runs
            WHERE (requester_session_key IN ({placeholders}) OR controller_session_key IN ({placeholders})
                   OR requester_session_key LIKE ? OR controller_session_key LIKE ?)
              AND created_at >= ?
            ORDER BY created_at ASC
            """,
            (*key_candidates, *key_candidates, f"{base_session_key}%", f"{base_session_key}%", min_created_at_ms - 10_000),
        ).fetchall()

        child_keys_seen: dict[str, dict[str, Any]] = {}
        for r_id, c_key, ctrl_key, req_key, c_at, p_json in subagent_rows:
            child_keys_seen[c_key] = {
                "run_id": r_id,
                "child_session_key": c_key,
                "controller_session_key": ctrl_key,
                "requester_session_key": req_key,
                "created_at": c_at,
                "payload": json.loads(p_json) if p_json else {},
            }

        win_children = agent_conn.execute(
            f"""
            SELECT session_id, session_key, status, model_provider, model, display_name, started_at, ended_at
            FROM session_windows
            WHERE (parent_session_key IN ({placeholders}) OR spawned_by IN ({placeholders})
                   OR parent_session_key LIKE ? OR spawned_by LIKE ?)
              AND created_at >= ?
            ORDER BY created_at ASC
            """,
            (*key_candidates, *key_candidates, f"{base_session_key}%", f"{base_session_key}%", min_created_at_ms - 10_000),
        ).fetchall()

        for c_sid, c_key, c_status, c_prov, c_mod, c_disp, c_start, c_end in win_children:
            entry = child_keys_seen.setdefault(c_key, {"child_session_key": c_key})
            entry.update(
                {
                    "session_id": c_sid,
                    "status": c_status,
                    "model": f"{c_prov}/{c_mod}" if c_prov and c_mod else c_mod,
                    "display_name": c_disp,
                    "started_at": c_start,
                    "ended_at": c_end,
                }
            )

        # 为仅在 subagent_runs 表中查到的子会话补全缺失的 session_id 信息。
        for c_key, entry in child_keys_seen.items():
            if "session_id" not in entry:
                w = agent_conn.execute(
                    "SELECT session_id, status, model_provider, model, display_name, started_at, ended_at FROM session_windows WHERE session_key=? ORDER BY updated_at DESC LIMIT 1",
                    (c_key,),
                ).fetchone()
                if w:
                    entry.update(
                        {
                            "session_id": w[0],
                            "status": w[1],
                            "model": f"{w[2]}/{w[3]}" if w[2] and w[3] else w[3],
                            "display_name": w[4],
                            "started_at": w[5],
                            "ended_at": w[6],
                        }
                    )
            if entry.get("session_id"):
                tr = _extract_session_transcript(agent_conn, entry["session_id"])
                entry["tool_call_names"] = [tc["name"] for tc in tr["tool_calls"]]
                entry["tool_calls_count"] = len(tr["tool_calls"])
                entry["final_text_preview"] = tr["final_text"][:1500]
                entry["errors"] = tr["errors"]

        direct_spawn_calls = [tc for tc in main_transcript["tool_calls"] if tc.get("name") == "sessions_spawn"]
        code_mode_spawn_calls = [
            tc
            for tc in main_transcript["tool_calls"]
            if tc.get("name") == "exec"
            and "sessions_spawn" in str(tc.get("arguments"))
            and ("spawn(" in str(tc.get("arguments")) or "spawn (" in str(tc.get("arguments")))
        ]

        return {
            "hook_name": hook_name,
            "main_session": {
                "session_id": main_session_id,
                "session_key": main_session_key,
                "status": main_status,
                "model": f"{provider}/{model}" if provider and model else model,
                "started_at": started_at,
                "ended_at": ended_at,
                "tool_calls": [
                    {
                        "seq": tc["seq"],
                        "name": tc["name"],
                        "arguments_preview": str(tc.get("arguments"))[:300],
                    }
                    for tc in main_transcript["tool_calls"]
                ],
                "direct_spawn_tool_calls": len(direct_spawn_calls),
                "code_mode_spawn_exec_calls": len(code_mode_spawn_calls),
                "sessions_spawn_count": len(direct_spawn_calls) or len(child_keys_seen),
                "usage": main_transcript["usage"],
                "errors": main_transcript["errors"],
            },
            "subagents": list(child_keys_seen.values()),
            "raw_final_reply": main_transcript["final_text"],
        }
    finally:
        agent_conn.close()
        state_conn.close()


def save_artifacts(
    review_payload: dict[str, Any],
    evidence: dict[str, Any],
    report_md: str,
) -> None:
    targets = [PRIMARY_ARTIFACTS_DIR, MIRROR_ARTIFACTS_DIR]
    sanitized_evidence = {
        k: v for k, v in evidence.items() if k != "raw_final_reply"
    }
    sanitized_evidence["raw_final_reply_length"] = len(evidence.get("raw_final_reply", ""))

    for d in targets:
        d.mkdir(parents=True, exist_ok=True)
        (d / "github-pr-review-payload.json").write_text(
            json.dumps(review_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (d / "subagent-evidence.json").write_text(
            json.dumps(sanitized_evidence, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (d / "review-report.md").write_text(report_md, encoding="utf-8")


def render_review_report_md(
    request: ReviewRequest,
    repo_path: pathlib.Path,
    result: ReviewResult,
) -> str:
    evidence = result.evidence
    review_payload = result.github_review_payload
    stats = review_payload.get("_mapping_stats", {})
    main_s = evidence["main_session"]
    subagents = evidence["subagents"]
    lines = [
        f"# PR #{request.pr_number} 自动代码审查报告",
        "",
        f"- **PR 标题**：{request.pr_title}",
        f"- **仓库路径**：`{repo_path}`",
        f"- **比较范围**：`{request.base_sha[:12]}...{request.head_sha[:12]}`",
        f"- **OpenClaw Run ID**：`{result.run_id}`",
        f"- **主隔离会话 ID**：`{main_s.get('session_id')}`（模型：`{main_s.get('model')}`，状态：`{main_s.get('status')}`）",
        f"- **子 Agent 派生次数**：{main_s.get('sessions_spawn_count')}（直调：`{main_s.get('direct_spawn_tool_calls', 0)}`，code-mode exec：`{main_s.get('code_mode_spawn_exec_calls', 0)}`，捕获子 Agent 会话数：{len(subagents)}）",
        f"- **行号映射统计**：总发现 {stats.get('total_findings', 0)} 条，行内评论 {stats.get('inline_count', 0)} 条，自动降级 {stats.get('downgraded_count', 0)} 条",
        "",
        "## 前置单测执行结果",
        "",
        "```text",
        result.test_summary,
        "```",
        "",
        "## OpenClaw 主 Agent 审查输出",
        "",
        evidence.get("raw_final_reply", "").strip(),
        "",
        "## 子 Agent 执行证据",
        "",
    ]
    for idx, sub in enumerate(subagents, start=1):
        lines.extend(
            [
                f"### 子 Agent {idx}",
                f"- **Session ID**：`{sub.get('session_id')}`",
                f"- **Session Key**：`{sub.get('child_session_key')}`",
                f"- **状态 / 模型**：`{sub.get('status')}` / `{sub.get('model')}`",
                f"- **调用工具**：`{', '.join(sub.get('tool_call_names', []))}`",
                "",
            ]
        )
    lines.extend(
        [
            "## 生成的 GitHub PR Review API Payload 预览",
            "",
            "```json",
            json.dumps(review_payload, ensure_ascii=False, indent=2),
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def process_mock_review(
    payload: dict[str, Any],
    request: ReviewRequest,
) -> ReviewResult:
    """同步执行 Mock 审查并保存本地产物。"""

    repo_path = pathlib.Path(request.local_path or "").resolve()
    extra_findings = payload.get("inject_test_findings")
    result = run_review(
        request,
        repo_path,
        evidence_loader=collect_openclaw_run_evidence,
        extra_findings=extra_findings if isinstance(extra_findings, list) else None,
    )
    evidence = result.evidence
    review_payload = result.github_review_payload
    report_md = render_review_report_md(request, repo_path, result)
    save_artifacts(review_payload, evidence, report_md)
    return result


def build_review_response(
    result: ReviewResult,
    *,
    status: str = "reviewed",
) -> dict[str, Any]:
    """生成 Mock 审查的简明 HTTP 响应。"""

    evidence = result.evidence
    review_payload = result.github_review_payload
    main_session = evidence.get("main_session", {})
    subagents = evidence.get("subagents", [])

    return {
        "ok": True,
        "status": status,
        "job_id": result.job_id,
        "job_status": "reviewed",
        "head_sha": result.head_sha,
        "run_id": result.run_id,
        "main_session_id": main_session.get("session_id"),
        "direct_spawn_tool_calls": main_session.get("direct_spawn_tool_calls", 0),
        "code_mode_spawn_exec_calls": main_session.get("code_mode_spawn_exec_calls", 0),
        "sessions_spawn_count": main_session.get("sessions_spawn_count", 0),
        "subagent_count": len(subagents),
        "mapping_stats": review_payload.get("_mapping_stats", {}),
    }


def job_record_to_response(record: JobRecord) -> dict[str, Any]:
    """返回查询任务时真正需要的状态和结果。"""

    result_data = None
    if record.result is not None:
        result_data = {
            "summary": record.result.summary,
            "findings": [item.to_dict() for item in record.result.findings],
            "github_review_payload": record.result.github_review_payload,
            "run_id": record.result.run_id,
            "test_summary": record.result.test_summary,
        }

    error_data = None
    if record.error_code is not None:
        error_data = {
            "code": record.error_code,
            "stage": record.error_stage,
            "message": record.error_message,
            "details": record.error_details,
            "retryable": record.retryable,
        }

    return {
        "ok": True,
        "job_id": record.job_id,
        "review_key": record.review_key,
        "status": record.status,
        "source": record.request.source,
        "repo_full_name": record.request.repo_full_name,
        "pr_number": record.request.pr_number,
        "head_sha": record.request.head_sha,
        "attempt_count": record.attempt_count,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "started_at": record.started_at,
        "finished_at": record.finished_at,
        "result": result_data,
        "error": error_data,
    }


def mark_job_failed_safely(
    job_store: JobStore,
    job_id: str,
    error: ReviewPipelineError,
) -> None:
    """尽力保存原始失败，不让二次落库异常覆盖它。"""

    try:
        job_store.mark_failed(job_id, error)
    except ReviewPipelineError:
        return


def execute_github_job(job_store: JobStore, request: ReviewRequest) -> None:
    """拉取指定 Commit、执行审查，再把 Review 发布回 GitHub。"""

    github_client: GitHubAppClient | None = None
    prepared: PreparedRepository | None = None
    try:
        job_store.mark_running(request.job_id)
        github_client = GitHubAppClient.from_env()
        prepared = github_client.prepare_repository(request)
        result = run_review(
            request,
            prepared.path,
            evidence_loader=collect_openclaw_run_evidence,
            workspace_root=github_client.config.workspace_root,
        )
        job_store.mark_reviewed(request.job_id, result)
        github_client.publish_review(request, result)
        job_store.mark_published(request.job_id)
    except ReviewPipelineError as exc:
        mark_job_failed_safely(job_store, request.job_id, exc)
    except Exception as exc:
        error = ReviewPipelineError(
            "unexpected GitHub background job failure",
            details={"error_type": type(exc).__name__},
            retryable=True,
        )
        mark_job_failed_safely(job_store, request.job_id, error)
    finally:
        if github_client is not None and prepared is not None:
            try:
                github_client.cleanup_repository(prepared)
            except ReviewPipelineError:
                pass


class ReviewWebhookServer(ThreadingHTTPServer):
    """同时持有 HTTP 服务、JobStore 和小型后台线程池。"""

    def __init__(
        self,
        server_address: tuple[str, int],
        job_store: JobStore,
        *,
        max_workers: int = 2,
    ) -> None:
        self.job_store = job_store
        self.background_executor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="github-review",
        )
        super().__init__(server_address, WebhookHandler)

    def server_close(self) -> None:
        self.background_executor.shutdown(wait=True, cancel_futures=False)
        super().server_close()


class WebhookHandler(BaseHTTPRequestHandler):
    server_version = "OpenClawPRWebhookRelay/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        # 屏蔽默认的 stderr HTTP 访问日志，避免干扰测试断言输出。
        return

    @property
    def review_server(self) -> ReviewWebhookServer:
        return self.server  # type: ignore[return-value]

    def _send_json(
        self,
        status_code: int,
        body: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/health":
            self._send_json(200, {"ok": True, "service": "webhook_gateway"})
            return
        if path.startswith("/jobs/"):
            job_id = unquote(path.removeprefix("/jobs/"))
            if not job_id or "/" in job_id:
                self._send_json(404, {"ok": False, "error": "job_not_found"})
                return
            try:
                record = self.review_server.job_store.get_job(job_id)
            except ReviewPipelineError as exc:
                self._send_pipeline_error(500, exc)
                return
            if record is None:
                self._send_json(404, {"ok": False, "error": "job_not_found"})
                return
            self._send_json(200, job_record_to_response(record))
            return
        self._send_json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        if self.path == "/webhook/mock":
            self._handle_mock_webhook()
            return
        if self.path == "/webhook/github":
            self._handle_github_webhook()
            return
        self._send_json(404, {"ok": False, "error": "not_found"})

    def _read_body(self) -> bytes | None:
        try:
            content_length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(400, {"ok": False, "error": "invalid_content_length"})
            return None
        if content_length <= 0:
            self._send_json(400, {"ok": False, "error": "empty_request_body"})
            return None
        return self.rfile.read(content_length)

    def _decode_json(self, raw_body: bytes) -> dict[str, Any] | None:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"ok": False, "error": "invalid_json"})
            return None
        if not isinstance(payload, dict):
            self._send_json(400, {"ok": False, "error": "invalid_json_object"})
            return None
        return payload

    def _send_pipeline_error(
        self,
        status_code: int,
        error: ReviewPipelineError,
    ) -> None:
        error_data = error.to_dict()
        self._send_json(
            status_code,
            {
                "ok": False,
                "error": error_data["error_code"],
                "stage": error_data["error_stage"],
                "message": error_data["error_message"],
                "retryable": error_data["retryable"],
                "details": error_data["details"],
            },
        )

    def _handle_mock_webhook(self) -> None:
        if self.client_address[0] not in {"127.0.0.1", "::1"}:
            self._send_json(403, {"ok": False, "error": "mock_endpoint_is_local_only"})
            return

        raw_body = self._read_body()
        if raw_body is None:
            return
        payload = self._decode_json(raw_body)
        if payload is None:
            return

        action = payload.get("action")
        if action not in {"opened", "synchronize", "reopened"}:
            self._send_json(
                200,
                {"ok": True, "status": "ignored_action", "action": action},
            )
            return

        request: ReviewRequest | None = None
        job_created = False
        try:
            request = build_mock_review_request(payload)
            record, job_created = self.review_server.job_store.create_or_get_job(request)
            if not job_created:
                if record.result is not None:
                    self._send_json(
                        200,
                        build_review_response(
                            record.result,
                            status="skipped_duplicate_review",
                        ),
                    )
                else:
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "status": "skipped_duplicate_review",
                            "job_id": record.job_id,
                            "job_status": record.status,
                            "head_sha": record.request.head_sha,
                        },
                    )
                return

            self.review_server.job_store.mark_running(request.job_id)
            result = process_mock_review(payload, request)
            self.review_server.job_store.mark_reviewed(request.job_id, result)
            self._send_json(200, build_review_response(result))
        except InvalidReviewRequestError as exc:
            if request is not None and job_created:
                mark_job_failed_safely(
                    self.review_server.job_store,
                    request.job_id,
                    exc,
                )
            self._send_pipeline_error(400, exc)
        except ReviewPipelineError as exc:
            if request is not None and job_created:
                mark_job_failed_safely(
                    self.review_server.job_store,
                    request.job_id,
                    exc,
                )
            self._send_pipeline_error(500, exc)
        except Exception as exc:
            error = ReviewPipelineError(
                "unexpected mock review failure",
                details={"error_type": type(exc).__name__},
            )
            if request is not None and job_created:
                mark_job_failed_safely(
                    self.review_server.job_store,
                    request.job_id,
                    error,
                )
            self._send_pipeline_error(500, error)

    def _handle_github_webhook(self) -> None:
        raw_body = self._read_body()
        if raw_body is None:
            return

        signature = self.headers.get("X-Hub-Signature-256")
        if not verify_github_signature(raw_body, signature, get_webhook_secret()):
            self._send_json(401, {"ok": False, "error": "invalid_hmac_signature"})
            return

        event_type = self.headers.get("X-GitHub-Event")
        if event_type != "pull_request":
            self._send_json(
                200,
                {"ok": True, "status": "ignored_event", "event": event_type},
            )
            return

        payload = self._decode_json(raw_body)
        if payload is None:
            return

        action = payload.get("action")
        if action not in {"opened", "synchronize", "reopened"}:
            self._send_json(
                200,
                {"ok": True, "status": "ignored_action", "action": action},
            )
            return

        try:
            request = build_github_review_request(
                payload,
                self.headers.get("X-GitHub-Delivery"),
            )
            record, created = self.review_server.job_store.create_or_get_job(request)
        except InvalidReviewRequestError as exc:
            self._send_pipeline_error(400, exc)
            return
        except ReviewPipelineError as exc:
            self._send_pipeline_error(500, exc)
            return

        status_url = f"/jobs/{record.job_id}"
        if not created:
            self._send_json(
                202,
                {
                    "ok": True,
                    "status": "existing_job",
                    "job_id": record.job_id,
                    "job_status": record.status,
                    "status_url": status_url,
                },
                headers={"Location": status_url},
            )
            return

        try:
            self.review_server.background_executor.submit(
                execute_github_job,
                self.review_server.job_store,
                request,
            )
        except RuntimeError as exc:
            error = JobDispatchError(
                "failed to submit GitHub review job",
                details={"error_type": type(exc).__name__},
            )
            mark_job_failed_safely(
                self.review_server.job_store,
                request.job_id,
                error,
            )
            self._send_pipeline_error(503, error)
            return

        self._send_json(
            202,
            {
                "ok": True,
                "status": "accepted",
                "job_id": record.job_id,
                "job_status": record.status,
                "status_url": status_url,
            },
            headers={"Location": status_url},
        )


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    job_store: JobStore | None = None,
    max_workers: int = 2,
) -> ReviewWebhookServer:
    store = job_store or JobStore(DEFAULT_JOB_DB_PATH)
    store.initialize()
    return ReviewWebhookServer(
        (host, port),
        store,
        max_workers=max_workers,
    )


def main() -> None:
    host = os.environ.get("GATEWAY_HOST", "127.0.0.1")
    port = int(os.environ.get("GATEWAY_PORT", "8765"))
    server = create_server(host, port)
    print(
        "Webhook relay listening on "
        f"http://{host}:{server.server_address[1]}/webhook/mock and /webhook/github"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
