"""统一的代码审查流水线异常。"""

from __future__ import annotations

from typing import Any, Mapping


class ReviewPipelineError(Exception):
    """所有可预期流水线异常的基类。"""

    code = "review_pipeline_error"
    stage = "unknown"
    retryable = False

    def __init__(
        self,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.details = dict(details or {})
        if retryable is not None:
            self.retryable = retryable

    def to_dict(self) -> dict[str, Any]:
        """返回可直接写入 SQLite 或日志的错误信息。"""

        return {
            "error_code": self.code,
            "error_stage": self.stage,
            "error_message": self.message,
            "retryable": self.retryable,
            "details": self.details,
        }


class InvalidReviewRequestError(ReviewPipelineError):
    code = "invalid_review_request"
    stage = "validate_request"


class RepositoryPrepareError(ReviewPipelineError):
    code = "repository_prepare_failed"
    stage = "prepare_repository"
    retryable = True


class RepositoryRevisionMismatchError(ReviewPipelineError):
    code = "repository_revision_mismatch"
    stage = "prepare_repository"


class GitHubAuthenticationError(ReviewPipelineError):
    code = "github_authentication_failed"
    stage = "authenticate_github"
    retryable = True


class TestRunnerError(ReviewPipelineError):
    code = "test_runner_failed"
    stage = "collect_context"


class AgentExecutionError(ReviewPipelineError):
    code = "agent_execution_failed"
    stage = "run_agent"
    retryable = True


class AgentOutputError(ReviewPipelineError):
    code = "invalid_agent_output"
    stage = "parse_agent_output"


class ReviewPublishError(ReviewPipelineError):
    code = "review_publish_failed"
    stage = "publish_review"
    retryable = True


class JobStoreError(ReviewPipelineError):
    code = "job_store_failed"
    stage = "persist_job"
    retryable = True


class JobDispatchError(ReviewPipelineError):
    code = "job_dispatch_failed"
    stage = "dispatch_job"
    retryable = True
