"""读取当前进程环境和本地 `.env.local` 配置。"""

from __future__ import annotations

import os
import pathlib
import shlex
from typing import Mapping


PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_LOCAL_ENV_PATH = PROJECT_ROOT / ".env.local"


def load_runtime_config(
    environ: Mapping[str, str] | None = None,
    *,
    local_env_path: pathlib.Path = DEFAULT_LOCAL_ENV_PATH,
) -> dict[str, str]:
    """
    返回运行时配置。

    默认先读取 `.env.local`，再用系统环境变量覆盖。显式传入
    `environ` 时只使用该映射，便于隔离验证。
    """

    if environ is not None:
        return dict(environ)

    values: dict[str, str] = {}
    if local_env_path.is_file():
        try:
            lines = local_env_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        for raw_line in lines:
            try:
                parts = shlex.split(raw_line, comments=True, posix=True)
            except ValueError:
                continue
            if not parts:
                continue
            if parts[0] == "export":
                parts = parts[1:]
            if len(parts) != 1 or "=" not in parts[0]:
                continue
            name, value = parts[0].split("=", 1)
            if name.isidentifier():
                values[name] = value

    values.update(os.environ)
    return values
