"""使用 SQLite 保存代码审查任务状态。"""

from __future__ import annotations

import json
import pathlib
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, Sequence

if __package__:
    from .review_errors import JobStoreError, ReviewPipelineError
    from .review_models import ReviewFinding, ReviewRequest, ReviewResult
else:
    from review_errors import JobStoreError, ReviewPipelineError
    from review_models import ReviewFinding, ReviewRequest, ReviewResult

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_JOB_DB_PATH = PROJECT_ROOT / "artifacts" / "review_jobs.sqlite3"

JobStatus = Literal["received", "running", "reviewed", "published", "failed"]

_DEDUPLICATED_STATUSES = ("received", "running", "reviewed", "published")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS review_jobs (
    job_id TEXT PRIMARY KEY,
    review_key TEXT NOT NULL,

    source TEXT NOT NULL CHECK (source IN ('mock', 'github')),
    repo_full_name TEXT NOT NULL,
    pr_number INTEGER NOT NULL CHECK (pr_number > 0),
    head_sha TEXT NOT NULL,

    status TEXT NOT NULL CHECK (
        status IN ('received', 'running', 'reviewed', 'published', 'failed')
    ),
    request_json TEXT NOT NULL,
    result_json TEXT,

    error_code TEXT,
    error_stage TEXT,
    error_message TEXT,
    error_details_json TEXT,
    retryable INTEGER NOT NULL DEFAULT 0 CHECK (retryable IN (0, 1)),

    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),

    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_review_jobs_review_key
    ON review_jobs(source, review_key);

CREATE INDEX IF NOT EXISTS idx_review_jobs_status
    ON review_jobs(status);
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


@dataclass(frozen=True)
class JobRecord:
    """SQLite 中的一条审查任务记录。"""

    job_id: str
    review_key: str
    status: JobStatus
    request: ReviewRequest
    result: ReviewResult | None

    error_code: str | None
    error_stage: str | None
    error_message: str | None
    error_details: dict[str, Any]
    retryable: bool

    attempt_count: int
    created_at: str
    updated_at: str
    started_at: str | None
    finished_at: str | None


class JobStore:
    """审查任务的 SQLite 持久化入口。"""

    def __init__(self, db_path: pathlib.Path | str = DEFAULT_JOB_DB_PATH) -> None:
        self.db_path = pathlib.Path(db_path)

    def initialize(self) -> None:
        """创建数据库目录、任务表和索引。"""

        conn = None
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = self._connect()
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(_SCHEMA)
            conn.commit()
        except sqlite3.Error as exc:
            raise JobStoreError(
                "failed to initialize job database",
                details={"db_path": str(self.db_path)},
            ) from exc
        finally:
            if conn is not None:
                conn.close()

    def create_or_get_job(
        self,
        request: ReviewRequest,
    ) -> tuple[JobRecord, bool]:
        """原子地创建任务；重复时返回已有任务和 ``False``。"""

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")

            if not request.force_rerun:
                placeholders = ", ".join("?" for _ in _DEDUPLICATED_STATUSES)
                row = conn.execute(
                    f"""
                    SELECT *
                    FROM review_jobs
                    WHERE source = ?
                      AND review_key = ?
                      AND status IN ({placeholders})
                    ORDER BY rowid DESC
                    LIMIT 1
                    """,
                    (request.source, request.review_key, *_DEDUPLICATED_STATUSES),
                ).fetchone()
                if row is not None:
                    conn.commit()
                    return self._row_to_record(row), False

            now = _utc_now()
            conn.execute(
                """
                INSERT INTO review_jobs (
                    job_id, review_key, source, repo_full_name, pr_number,
                    head_sha, status, request_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 'received', ?, ?, ?)
                """,
                (
                    request.job_id,
                    request.review_key,
                    request.source,
                    request.repo_full_name,
                    request.pr_number,
                    request.head_sha,
                    _json_dumps(request.to_dict()),
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM review_jobs WHERE job_id = ?",
                (request.job_id,),
            ).fetchone()
            conn.commit()
            if row is None:
                raise JobStoreError(
                    "created job could not be read back",
                    details={"job_id": request.job_id},
                )
            return self._row_to_record(row), True
        except JobStoreError:
            conn.rollback()
            raise
        except (sqlite3.Error, TypeError, ValueError) as exc:
            conn.rollback()
            raise JobStoreError(
                "failed to create or find review job",
                details={
                    "job_id": request.job_id,
                    "review_key": request.review_key,
                    "db_path": str(self.db_path),
                },
            ) from exc
        finally:
            conn.close()

    def get_job(self, job_id: str) -> JobRecord | None:
        """根据 ``job_id`` 查询任务。"""

        conn = None
        try:
            conn = self._connect()
            row = conn.execute(
                "SELECT * FROM review_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            return self._row_to_record(row) if row is not None else None
        except JobStoreError:
            raise
        except (sqlite3.Error, TypeError, ValueError) as exc:
            raise JobStoreError(
                "failed to read review job",
                details={"job_id": job_id, "db_path": str(self.db_path)},
            ) from exc
        finally:
            if conn is not None:
                conn.close()

    def mark_running(self, job_id: str) -> JobRecord:
        """把任务从 ``received`` 改为 ``running``。"""

        now = _utc_now()
        return self._transition(
            job_id=job_id,
            allowed_from=("received",),
            target_status="running",
            assignments=(
                "started_at = COALESCE(started_at, ?)",
                "attempt_count = attempt_count + 1",
            ),
            values=(now,),
            now=now,
        )

    def mark_reviewed(self, job_id: str, result: ReviewResult) -> JobRecord:
        """保存审查结果，并把任务改为 ``reviewed``。"""

        if result.job_id != job_id:
            raise JobStoreError(
                "review result job_id does not match target job",
                details={"job_id": job_id, "result_job_id": result.job_id},
            )

        now = _utc_now()
        return self._transition(
            job_id=job_id,
            allowed_from=("running",),
            target_status="reviewed",
            assignments=(
                "result_json = ?",
                "error_code = NULL",
                "error_stage = NULL",
                "error_message = NULL",
                "error_details_json = NULL",
                "retryable = 0",
                "finished_at = ?",
            ),
            values=(_json_dumps(result.to_dict()), now),
            now=now,
        )

    def mark_published(self, job_id: str) -> JobRecord:
        """把已审查任务改为 ``published``。"""

        now = _utc_now()
        return self._transition(
            job_id=job_id,
            allowed_from=("reviewed",),
            target_status="published",
            assignments=("finished_at = ?",),
            values=(now,),
            now=now,
        )

    def mark_failed(
        self,
        job_id: str,
        error: ReviewPipelineError,
    ) -> JobRecord:
        """保存流水线异常，并把任务改为 ``failed``。"""

        error_data = error.to_dict()
        now = _utc_now()
        return self._transition(
            job_id=job_id,
            allowed_from=("received", "running", "reviewed"),
            target_status="failed",
            assignments=(
                "error_code = ?",
                "error_stage = ?",
                "error_message = ?",
                "error_details_json = ?",
                "retryable = ?",
                "finished_at = ?",
            ),
            values=(
                error_data["error_code"],
                error_data["error_stage"],
                error_data["error_message"],
                _json_dumps(error_data["details"]),
                int(bool(error_data["retryable"])),
                now,
            ),
            now=now,
        )

    def _transition(
        self,
        *,
        job_id: str,
        allowed_from: Sequence[str],
        target_status: JobStatus,
        assignments: Sequence[str],
        values: Sequence[Any],
        now: str,
    ) -> JobRecord:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            placeholders = ", ".join("?" for _ in allowed_from)
            sql = f"""
                UPDATE review_jobs
                SET status = ?,
                    {", ".join(assignments)},
                    updated_at = ?
                WHERE job_id = ?
                  AND status IN ({placeholders})
            """
            cursor = conn.execute(
                sql,
                (target_status, *values, now, job_id, *allowed_from),
            )
            if cursor.rowcount != 1:
                current = conn.execute(
                    "SELECT status FROM review_jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if current is None:
                    message = "review job does not exist"
                    details = {"job_id": job_id}
                else:
                    message = "invalid review job status transition"
                    details = {
                        "job_id": job_id,
                        "current_status": current["status"],
                        "target_status": target_status,
                        "allowed_from": list(allowed_from),
                    }
                raise JobStoreError(
                    message,
                    details=details,
                    retryable=False,
                )

            row = conn.execute(
                "SELECT * FROM review_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            conn.commit()
            if row is None:
                raise JobStoreError(
                    "updated job could not be read back",
                    details={"job_id": job_id},
                )
            return self._row_to_record(row)
        except JobStoreError:
            conn.rollback()
            raise
        except (sqlite3.Error, TypeError, ValueError) as exc:
            conn.rollback()
            raise JobStoreError(
                "failed to update review job",
                details={
                    "job_id": job_id,
                    "target_status": target_status,
                    "db_path": str(self.db_path),
                },
            ) from exc
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA foreign_keys = ON")
            return conn
        except sqlite3.Error as exc:
            raise JobStoreError(
                "failed to connect to job database",
                details={"db_path": str(self.db_path)},
            ) from exc

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> JobRecord:
        try:
            request_data = json.loads(row["request_json"])
            request = ReviewRequest(**request_data)

            result = None
            if row["result_json"]:
                result_data = json.loads(row["result_json"])
                result_data["findings"] = [
                    ReviewFinding(**item)
                    for item in result_data.get("findings", [])
                ]
                result = ReviewResult(**result_data)

            error_details = {}
            if row["error_details_json"]:
                parsed_details = json.loads(row["error_details_json"])
                if isinstance(parsed_details, dict):
                    error_details = parsed_details

            return JobRecord(
                job_id=row["job_id"],
                review_key=row["review_key"],
                status=row["status"],
                request=request,
                result=result,
                error_code=row["error_code"],
                error_stage=row["error_stage"],
                error_message=row["error_message"],
                error_details=error_details,
                retryable=bool(row["retryable"]),
                attempt_count=row["attempt_count"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                started_at=row["started_at"],
                finished_at=row["finished_at"],
            )
        except (json.JSONDecodeError, TypeError, ValueError, KeyError) as exc:
            raise JobStoreError(
                "stored review job is invalid",
                details={"job_id": row["job_id"]},
            ) from exc
