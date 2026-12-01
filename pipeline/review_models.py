"""Mock 与 GitHub 审查入口共用的数据结构。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

if __package__:
    from .review_errors import AgentOutputError, InvalidReviewRequestError
else:
    from review_errors import AgentOutputError, InvalidReviewRequestError

ReviewSource = Literal["mock", "github"]


def _require_text(field_name: str, value: object) -> None:
    if not isinstance(value, str) or not value.strip():
        raise InvalidReviewRequestError(
            f"{field_name} must be a non-empty string",
            details={"field": field_name},
        )


@dataclass(frozen=True)
class ReviewRequest:
    """描述一次代码审查要处理的仓库、PR 和 Commit。"""

    job_id: str
    source: ReviewSource

    repo_full_name: str
    pr_number: int
    pr_title: str
    pr_body: str
    action: str

    base_ref: str
    base_sha: str
    head_ref: str
    head_sha: str

    local_path: str | None = None
    github_installation_id: int | None = None
    github_delivery_id: str | None = None

    force_rerun: bool = False

    def __post_init__(self) -> None:
        for field_name in (
            "job_id",
            "repo_full_name",
            "pr_title",
            "action",
            "base_ref",
            "base_sha",
            "head_ref",
            "head_sha",
        ):
            _require_text(field_name, getattr(self, field_name))

        if self.source not in ("mock", "github"):
            raise InvalidReviewRequestError(
                "source must be mock or github",
                details={"field": "source", "value": self.source},
            )

        if (
            not isinstance(self.pr_number, int)
            or isinstance(self.pr_number, bool)
            or self.pr_number <= 0
        ):
            raise InvalidReviewRequestError(
                "pr_number must be a positive integer",
                details={"field": "pr_number", "value": self.pr_number},
            )

        if not isinstance(self.pr_body, str):
            raise InvalidReviewRequestError(
                "pr_body must be a string",
                details={"field": "pr_body"},
            )

        if not isinstance(self.force_rerun, bool):
            raise InvalidReviewRequestError(
                "force_rerun must be a boolean",
                details={"field": "force_rerun"},
            )

        if self.source == "mock":
            _require_text("local_path", self.local_path)
            if self.github_installation_id is not None or self.github_delivery_id is not None:
                raise InvalidReviewRequestError(
                    "mock request must not contain GitHub delivery fields",
                    details={"field": "github_installation_id/github_delivery_id"},
                )
        else:
            if self.local_path is not None:
                raise InvalidReviewRequestError(
                    "github request must not contain local_path",
                    details={"field": "local_path"},
                )
            if (
                not isinstance(self.github_installation_id, int)
                or isinstance(self.github_installation_id, bool)
                or self.github_installation_id <= 0
            ):
                raise InvalidReviewRequestError(
                    "github_installation_id must be a positive integer",
                    details={
                        "field": "github_installation_id",
                        "value": self.github_installation_id,
                    },
                )
            _require_text("github_delivery_id", self.github_delivery_id)
            if self.force_rerun:
                raise InvalidReviewRequestError(
                    "force_rerun is only available for mock requests",
                    details={"field": "force_rerun"},
                )

    @property
    def review_key(self) -> str:
        """返回仓库、PR 和代码版本组成的去重键。"""

        return f"{self.repo_full_name}:{self.pr_number}:{self.head_sha}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ReviewFinding:
    """Agent 发现的一条代码问题。"""

    axis: str
    file: str
    line: int | None
    severity: str
    title: str
    body: str
    suggestion: str

    def __post_init__(self) -> None:
        for field_name in ("axis", "file", "severity", "title", "body"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise AgentOutputError(
                    f"{field_name} must be a non-empty string",
                    details={"field": field_name},
                )

        if self.line is not None and (
            not isinstance(self.line, int)
            or isinstance(self.line, bool)
            or self.line <= 0
        ):
            raise AgentOutputError(
                "finding line must be a positive integer or None",
                details={"field": "line", "value": self.line},
            )

        if not isinstance(self.suggestion, str):
            raise AgentOutputError(
                "suggestion must be a string",
                details={"field": "suggestion"},
            )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ReviewResult:
    """一次成功完成的代码审查结果。"""

    job_id: str
    repo_full_name: str
    pr_number: int
    head_sha: str

    summary: str
    findings: list[ReviewFinding]
    github_review_payload: dict[str, Any]
    evidence: dict[str, Any] = field(default_factory=dict)
    run_id: str | None = None
    test_summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
