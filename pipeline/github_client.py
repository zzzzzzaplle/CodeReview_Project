"""GitHub App 鉴权与指定 PR 代码版本准备。"""

from __future__ import annotations

import base64
import json
import os
import pathlib
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Mapping

import jwt

if __package__:
    from .review_errors import (
        GitHubAuthenticationError,
        RepositoryPrepareError,
        RepositoryRevisionMismatchError,
        ReviewPipelineError,
        ReviewPublishError,
    )
    from .review_models import ReviewRequest, ReviewResult
    from .runtime_config import load_runtime_config
else:
    from review_errors import (
        GitHubAuthenticationError,
        RepositoryPrepareError,
        RepositoryRevisionMismatchError,
        ReviewPipelineError,
        ReviewPublishError,
    )
    from review_models import ReviewRequest, ReviewResult
    from runtime_config import load_runtime_config


PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_WORKSPACE_ROOT = (
    pathlib.Path.home()
    / "CodeReview_Project"
    / "demo"
    / "openclaw-workspace"
)
DEFAULT_CHECKOUT_ROOT = DEFAULT_WORKSPACE_ROOT / "github-checkouts"

_REPO_FULL_NAME = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?/[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?$"
)
_FULL_SHA = re.compile(r"^[0-9a-fA-F]{40}$")


@dataclass(frozen=True)
class GitHubAppConfig:
    """GitHub App 运行时配置，私钥只保存文件路径。"""

    app_id: str
    private_key_path: pathlib.Path
    checkout_root: pathlib.Path = DEFAULT_CHECKOUT_ROOT
    workspace_root: pathlib.Path = DEFAULT_WORKSPACE_ROOT
    api_base_url: str = "https://api.github.com"
    git_base_url: str = "https://github.com"
    api_version: str = "2026-03-10"
    request_timeout_seconds: int = 30
    git_timeout_seconds: int = 300

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
    ) -> "GitHubAppConfig":
        """从环境变量读取配置，不自动读取或打印秘密文件。"""

        values = load_runtime_config(environ)
        app_id = values.get("GITHUB_APP_ID", "").strip()
        private_key_value = values.get("GITHUB_APP_PRIVATE_KEY_PATH", "").strip()
        if not app_id:
            raise GitHubAuthenticationError(
                "GITHUB_APP_ID is not configured",
                details={"environment_variable": "GITHUB_APP_ID"},
                retryable=False,
            )
        if private_key_value:
            private_key_path = pathlib.Path(private_key_value).expanduser()
            if not private_key_path.is_absolute():
                private_key_path = PROJECT_ROOT / private_key_path
            private_key_path = private_key_path.resolve()
        else:
            private_key_candidates = sorted(
                PROJECT_ROOT.glob("*.private-key.pem")
            )
            if len(private_key_candidates) != 1:
                raise GitHubAuthenticationError(
                    "GitHub App private key path is ambiguous",
                    details={
                        "environment_variable": "GITHUB_APP_PRIVATE_KEY_PATH",
                        "matching_private_key_count": len(private_key_candidates),
                    },
                    retryable=False,
                )
            private_key_path = private_key_candidates[0].resolve()
        if not private_key_path.is_file():
            raise GitHubAuthenticationError(
                "GitHub App private key file was not found",
                details={"private_key_path": str(private_key_path)},
                retryable=False,
            )

        checkout_value = values.get("GITHUB_CHECKOUT_ROOT", "").strip()
        checkout_root = (
            pathlib.Path(checkout_value).expanduser()
            if checkout_value
            else DEFAULT_CHECKOUT_ROOT
        ).resolve()
        workspace_value = values.get("GITHUB_WORKSPACE_ROOT", "").strip()
        workspace_root = (
            pathlib.Path(workspace_value).expanduser()
            if workspace_value
            else DEFAULT_WORKSPACE_ROOT
        ).resolve()
        if workspace_root != checkout_root and workspace_root not in checkout_root.parents:
            raise GitHubAuthenticationError(
                "GITHUB_CHECKOUT_ROOT must be inside GITHUB_WORKSPACE_ROOT",
                details={
                    "checkout_root": str(checkout_root),
                    "workspace_root": str(workspace_root),
                },
                retryable=False,
            )

        return cls(
            app_id=app_id,
            private_key_path=private_key_path,
            checkout_root=checkout_root,
            workspace_root=workspace_root,
            api_base_url=values.get(
                "GITHUB_API_BASE_URL",
                "https://api.github.com",
            ).rstrip("/"),
            git_base_url=values.get(
                "GITHUB_GIT_BASE_URL",
                "https://github.com",
            ).rstrip("/"),
            api_version=values.get(
                "GITHUB_API_VERSION",
                "2026-03-10",
            ),
        )


@dataclass(frozen=True)
class InstallationAccessToken:
    """短期 GitHub App 安装令牌，不应落库或写入日志。"""

    token: str = field(repr=False)
    expires_at: str
    permissions: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class PreparedRepository:
    """已按 Webhook 中的 Commit 完成校验和检出的仓库。"""

    path: pathlib.Path
    base_sha: str
    head_sha: str


@dataclass(frozen=True)
class PublishedReview:
    """GitHub 已接收的 PR Review 摘要。"""

    review_id: int
    state: str
    html_url: str | None
    commit_id: str | None
    submitted_at: str | None


class GitHubAppClient:
    """GitHub App 的鉴权、安装令牌和仓库准备入口。"""

    def __init__(self, config: GitHubAppConfig) -> None:
        self.config = config

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
    ) -> "GitHubAppClient":
        return cls(GitHubAppConfig.from_env(environ))

    def generate_app_jwt(self, *, now: int | None = None) -> str:
        """使用 RS256 生成有效期不超过 10 分钟的 GitHub App JWT。"""

        issued_at = int(time.time() if now is None else now)
        try:
            private_key = self.config.private_key_path.read_bytes()
            encoded = jwt.encode(
                {
                    "iat": issued_at - 60,
                    "exp": issued_at + 9 * 60,
                    "iss": self.config.app_id,
                },
                private_key,
                algorithm="RS256",
            )
        except (OSError, ValueError, TypeError, jwt.PyJWTError) as exc:
            raise GitHubAuthenticationError(
                "failed to generate GitHub App JWT",
                details={
                    "private_key_path": str(self.config.private_key_path),
                    "error_type": type(exc).__name__,
                },
                retryable=False,
            ) from exc
        return encoded

    def get_app_identity(self) -> dict[str, Any]:
        """调用 ``GET /app`` 校验 App ID 和私钥是否匹配。"""

        response = self._request_json(
            "GET",
            "/app",
            bearer_token=self.generate_app_jwt(),
        )
        return {
            "id": response.get("id"),
            "slug": response.get("slug"),
            "name": response.get("name"),
            "owner": (response.get("owner") or {}).get("login")
            if isinstance(response.get("owner"), dict)
            else None,
        }

    def create_installation_token(
        self,
        installation_id: int,
        *,
        repo_full_name: str,
    ) -> InstallationAccessToken:
        """为当前任务换取一枚限定到单仓库的短期令牌。"""

        if not isinstance(installation_id, int) or installation_id <= 0:
            raise GitHubAuthenticationError(
                "GitHub installation ID is invalid",
                details={"installation_id": installation_id},
                retryable=False,
            )
        _, repo_name = self._split_repo_full_name(repo_full_name)
        response = self._request_json(
            "POST",
            f"/app/installations/{installation_id}/access_tokens",
            bearer_token=self.generate_app_jwt(),
            payload={"repositories": [repo_name]},
        )
        token = response.get("token")
        expires_at = response.get("expires_at")
        if not isinstance(token, str) or not token:
            raise GitHubAuthenticationError(
                "GitHub installation token response did not contain a token",
                details={"installation_id": installation_id},
            )
        if not isinstance(expires_at, str) or not expires_at:
            raise GitHubAuthenticationError(
                "GitHub installation token response did not contain expires_at",
                details={"installation_id": installation_id},
            )
        raw_permissions = response.get("permissions")
        permissions = (
            {
                str(name): str(level)
                for name, level in raw_permissions.items()
            }
            if isinstance(raw_permissions, dict)
            else {}
        )
        return InstallationAccessToken(
            token=token,
            expires_at=expires_at,
            permissions=permissions,
        )

    def prepare_repository(self, request: ReviewRequest) -> PreparedRepository:
        """换取短期令牌，拉取 PR 对应历史，并检出指定 head SHA。"""

        if request.source != "github" or request.github_installation_id is None:
            raise RepositoryPrepareError(
                "prepare_repository requires a GitHub ReviewRequest",
                details={"source": request.source},
                retryable=False,
            )
        access = self.create_installation_token(
            request.github_installation_id,
            repo_full_name=request.repo_full_name,
        )
        return self.checkout_repository(request, access.token)

    def publish_review(
        self,
        request: ReviewRequest,
        result: ReviewResult,
    ) -> PublishedReview:
        """使用当前 GitHub App 把审查结果发布到对应 PR。"""

        if request.source != "github" or request.github_installation_id is None:
            raise ReviewPublishError(
                "publish_review requires a GitHub ReviewRequest",
                details={"source": request.source},
                retryable=False,
            )
        if (
            result.job_id != request.job_id
            or result.repo_full_name != request.repo_full_name
            or result.pr_number != request.pr_number
            or result.head_sha != request.head_sha
        ):
            raise ReviewPublishError(
                "ReviewResult does not match ReviewRequest",
                details={
                    "request_job_id": request.job_id,
                    "result_job_id": result.job_id,
                    "request_repo": request.repo_full_name,
                    "result_repo": result.repo_full_name,
                    "request_pr_number": request.pr_number,
                    "result_pr_number": result.pr_number,
                    "request_head_sha": request.head_sha,
                    "result_head_sha": result.head_sha,
                },
                retryable=False,
            )

        source_payload = result.github_review_payload
        commit_id = source_payload.get("commit_id")
        event = source_payload.get("event")
        body = source_payload.get("body")
        comments = source_payload.get("comments", [])
        if commit_id != request.head_sha:
            raise ReviewPublishError(
                "GitHub Review payload commit_id does not match PR head SHA",
                details={
                    "expected_head_sha": request.head_sha,
                    "payload_commit_id": commit_id,
                },
                retryable=False,
            )
        if event not in {"COMMENT", "APPROVE", "REQUEST_CHANGES"}:
            raise ReviewPublishError(
                "GitHub Review payload event is invalid",
                details={"event": event},
                retryable=False,
            )
        if not isinstance(body, str) or not body.strip():
            raise ReviewPublishError(
                "GitHub Review payload body is empty",
                retryable=False,
            )
        if not isinstance(comments, list) or not all(
            isinstance(item, dict) for item in comments
        ):
            raise ReviewPublishError(
                "GitHub Review payload comments are invalid",
                retryable=False,
            )

        owner, repo_name = self._split_repo_full_name(request.repo_full_name)
        access = self.create_installation_token(
            request.github_installation_id,
            repo_full_name=request.repo_full_name,
        )
        if access.permissions.get("pull_requests") != "write":
            raise ReviewPublishError(
                "GitHub App installation lacks Pull requests write permission",
                details={
                    "pull_requests_permission": access.permissions.get(
                        "pull_requests"
                    )
                },
                retryable=False,
            )
        response = self._request_json(
            "POST",
            f"/repos/{owner}/{repo_name}/pulls/{request.pr_number}/reviews",
            bearer_token=access.token,
            payload={
                "commit_id": commit_id,
                "event": event,
                "body": body,
                "comments": comments,
            },
            error_class=ReviewPublishError,
        )
        review_id = response.get("id")
        state = response.get("state")
        if not isinstance(review_id, int) or not isinstance(state, str):
            raise ReviewPublishError(
                "GitHub Review API returned an unexpected response",
                details={
                    "review_id_present": isinstance(review_id, int),
                    "state_present": isinstance(state, str),
                },
            )
        return PublishedReview(
            review_id=review_id,
            state=state,
            html_url=response.get("html_url")
            if isinstance(response.get("html_url"), str)
            else None,
            commit_id=response.get("commit_id")
            if isinstance(response.get("commit_id"), str)
            else None,
            submitted_at=response.get("submitted_at")
            if isinstance(response.get("submitted_at"), str)
            else None,
        )

    def checkout_repository(
        self,
        request: ReviewRequest,
        installation_token: str,
    ) -> PreparedRepository:
        """使用短期令牌拉取 base 分支和 PR head ref，再校验 SHA。"""

        owner, repo_name = self._split_repo_full_name(request.repo_full_name)
        self._validate_full_sha("base_sha", request.base_sha)
        self._validate_full_sha("head_sha", request.head_sha)
        if not installation_token:
            raise GitHubAuthenticationError(
                "GitHub installation token is empty",
                retryable=False,
            )

        checkout_root = self.config.checkout_root.resolve()
        safe_job_id = re.sub(r"[^A-Za-z0-9_.-]", "-", request.job_id)
        destination = (
            checkout_root
            / f"{owner}--{repo_name}"
            / f"pr-{request.pr_number}-{safe_job_id}"
        )
        destination_parent = destination.parent
        try:
            destination_parent.mkdir(parents=True, exist_ok=True)
            destination.mkdir()
        except FileExistsError as exc:
            raise RepositoryPrepareError(
                "GitHub checkout directory already exists",
                details={"repo_path": str(destination)},
                retryable=False,
            ) from exc
        except OSError as exc:
            raise RepositoryPrepareError(
                "failed to create GitHub checkout directory",
                details={"repo_path": str(destination)},
            ) from exc

        remote_url = f"{self.config.git_base_url}/{owner}/{repo_name}.git"
        git_env = self._authenticated_git_env(installation_token)
        try:
            self._run_git(["init", "--quiet"], destination)
            self._run_git(["remote", "add", "origin", remote_url], destination)
            ref_check = self._run_git(
                ["check-ref-format", f"refs/heads/{request.base_ref}"],
                destination,
                check=False,
            )
            if ref_check.returncode != 0:
                raise RepositoryPrepareError(
                    "GitHub PR base branch name is invalid",
                    details={"base_ref": request.base_ref},
                    retryable=False,
                )

            self._run_git(
                [
                    "fetch",
                    "--no-tags",
                    "origin",
                    f"+refs/heads/{request.base_ref}:refs/codereview/base",
                    f"+refs/pull/{request.pr_number}/head:refs/codereview/head",
                ],
                destination,
                env=git_env,
            )
            resolved_base = self._resolve_commit(destination, request.base_sha)
            resolved_head = self._resolve_commit(destination, request.head_sha)
            fetched_pr_head = self._resolve_commit(
                destination,
                "refs/codereview/head",
            )
            if resolved_base != request.base_sha.lower():
                raise RepositoryRevisionMismatchError(
                    "fetched base commit does not match ReviewRequest",
                    details={
                        "expected_base_sha": request.base_sha,
                        "actual_base_sha": resolved_base,
                    },
                )
            if (
                resolved_head != request.head_sha.lower()
                or fetched_pr_head != request.head_sha.lower()
            ):
                raise RepositoryRevisionMismatchError(
                    "fetched PR head does not match ReviewRequest",
                    details={
                        "expected_head_sha": request.head_sha,
                        "actual_head_sha": resolved_head,
                        "fetched_pr_head": fetched_pr_head,
                    },
                )
            self._run_git(
                ["checkout", "--detach", "--quiet", request.head_sha],
                destination,
            )
        except Exception:
            shutil.rmtree(destination, ignore_errors=True)
            raise

        return PreparedRepository(
            path=destination,
            base_sha=resolved_base,
            head_sha=resolved_head,
        )

    def cleanup_repository(self, prepared: PreparedRepository) -> None:
        """审查结束后删除本任务的隔离检出目录。"""

        checkout_root = self.config.checkout_root.resolve()
        repo_path = prepared.path.resolve()
        if checkout_root not in repo_path.parents:
            raise RepositoryPrepareError(
                "refused to clean a path outside GitHub checkout root",
                details={"repo_path": str(repo_path)},
                retryable=False,
            )
        shutil.rmtree(repo_path)

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        bearer_token: str,
        payload: dict[str, Any] | None = None,
        error_class: type[ReviewPipelineError] = GitHubAuthenticationError,
    ) -> dict[str, Any]:
        raw_body = None
        if payload is not None:
            raw_body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            f"{self.config.api_base_url}{path}",
            data=raw_body,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {bearer_token}",
                "Content-Type": "application/json",
                "User-Agent": "CodeReview-Project-GitHub-App",
                "X-GitHub-Api-Version": self.config.api_version,
            },
            method=method,
        )
        try:
            with urllib.request.urlopen(
                request,
                timeout=self.config.request_timeout_seconds,
            ) as response:
                parsed = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            response_body = exc.read().decode("utf-8", errors="replace")
            message = response_body[:1000]
            try:
                parsed_error = json.loads(response_body)
                if isinstance(parsed_error, dict):
                    message = str(parsed_error.get("message") or message)
            except json.JSONDecodeError:
                pass
            raise error_class(
                "GitHub App API request failed",
                details={
                    "status": exc.code,
                    "endpoint": path,
                    "github_message": message,
                },
                retryable=exc.code == 429 or exc.code >= 500,
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise error_class(
                "GitHub App API request could not be completed",
                details={
                    "endpoint": path,
                    "error_type": type(exc).__name__,
                },
            ) from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise error_class(
                "GitHub App API returned invalid JSON",
                details={"endpoint": path},
            ) from exc

        if not isinstance(parsed, dict):
            raise error_class(
                "GitHub App API returned an unexpected response",
                details={"endpoint": path},
            )
        return parsed

    def _authenticated_git_env(self, installation_token: str) -> dict[str, str]:
        env = os.environ.copy()
        if self.config.git_base_url.startswith("https://"):
            encoded = base64.b64encode(
                f"x-access-token:{installation_token}".encode("utf-8")
            ).decode("ascii")
            env.update(
                {
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": (
                        f"http.{self.config.git_base_url}/.extraheader"
                    ),
                    "GIT_CONFIG_VALUE_0": f"Authorization: Basic {encoded}",
                    "GIT_TERMINAL_PROMPT": "0",
                }
            )
        return env

    def _run_git(
        self,
        args: list[str],
        cwd: pathlib.Path,
        *,
        env: dict[str, str] | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=str(cwd),
                env=env,
                capture_output=True,
                text=True,
                timeout=self.config.git_timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RepositoryPrepareError(
                "failed to execute Git while preparing repository",
                details={
                    "repo_path": str(cwd),
                    "git_operation": args[0] if args else "unknown",
                    "error_type": type(exc).__name__,
                },
            ) from exc
        if check and result.returncode != 0:
            raise RepositoryPrepareError(
                "Git command failed while preparing repository",
                details={
                    "repo_path": str(cwd),
                    "git_operation": args[0] if args else "unknown",
                    "exit_code": result.returncode,
                    "stderr": result.stderr.strip()[:2000],
                },
            )
        return result

    def _resolve_commit(self, repo_path: pathlib.Path, revision: str) -> str:
        result = self._run_git(
            ["rev-parse", "--verify", f"{revision}^{{commit}}"],
            repo_path,
        )
        return result.stdout.strip().lower()

    @staticmethod
    def _split_repo_full_name(repo_full_name: str) -> tuple[str, str]:
        if not isinstance(repo_full_name, str) or not _REPO_FULL_NAME.fullmatch(
            repo_full_name
        ):
            raise RepositoryPrepareError(
                "GitHub repository name is invalid",
                details={"repo_full_name": repo_full_name},
                retryable=False,
            )
        owner, repo_name = repo_full_name.split("/", 1)
        return owner, repo_name

    @staticmethod
    def _validate_full_sha(field_name: str, value: str) -> None:
        if not isinstance(value, str) or not _FULL_SHA.fullmatch(value):
            raise RepositoryPrepareError(
                f"{field_name} must be a full 40-character commit SHA",
                details={"field": field_name, "value": value},
                retryable=False,
            )
