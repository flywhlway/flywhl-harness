"""控制台里保存的密钥：``~/.flywhl/secrets.toml``（0600），按环境变量名存。

- **读取时环境变量优先**：同名的环境变量设置了就用环境变量，这里存的只是“没设环境变量时的值”；
- **只在 harness 进程里用**：取值经 ``lookup`` 交给模型供应商、联网后端，不写进 ``os.environ``。
  bash、hook、MCP 服务器的子进程环境来自 ``os.environ``，拿不到这里的值；
- **不可读**：文件在凭证清单里（``policy/sensitive.py``），文件工具、bash 命令分析、Seatbelt / bubblewrap 都拒绝读写；
- **只写**：控制台只能设置或清除，接口不回传取值，只回传“有没有”。
"""

from __future__ import annotations

import contextlib
import os
import re
import tomllib
from pathlib import Path
from typing import Iterator, Mapping

from .config import flywhl_home

FILE_NAME = "secrets.toml"
NAME = re.compile(r"[A-Z_][A-Z0-9_]{0,127}")
MAX_VALUE = 8192


def secrets_path() -> Path:
    return flywhl_home() / FILE_NAME


def check_name(name: str) -> str:
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError("变量名只能用大写字母、数字和下划线，且不能以数字开头（如 OPENAI_API_KEY）")
    return name


def check_value(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("密钥不能为空")
    if len(value) > MAX_VALUE:
        raise ValueError(f"密钥超过 {MAX_VALUE} 个字符")
    if any(not c.isprintable() for c in value):
        raise ValueError("密钥里不能有换行或控制字符")
    return value.strip()


def load() -> dict[str, str]:
    """文件缺失或损坏时返回空表：读不到就当没存过，由调用方报“没有密钥”。"""
    try:
        data = tomllib.loads(secrets_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, str) and NAME.fullmatch(k)}


def lookup(name: str | None) -> str | None:
    """环境变量优先，其次是控制台里保存的。"""
    if not name:
        return None
    return os.environ.get(name) or load().get(name) or None


def status(name: str) -> str | None:
    """``"env"``（环境变量已设置）、``"saved"``（控制台保存过）或 None。两处都有时报 env：生效的是它。"""
    if os.environ.get(name):
        return "env"
    return "saved" if name in load() else None


def saved_names() -> list[str]:
    return sorted(load())


def put(name: str, value: str) -> None:
    data = load()
    data[check_name(name)] = check_value(value)
    _write(data)


def delete(name: str) -> bool:
    data = load()
    if check_name(name) not in data:
        return False
    del data[name]
    _write(data)
    return True


def _write(data: dict[str, str]) -> None:
    from .config_edit import dumps_toml

    path = secrets_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    body = dumps_toml(dict(sorted(data.items())))
    # 临时文件与正式文件同名前缀：凭证清单的 ``.secrets.toml*`` 一并覆盖，写到一半时也读不到
    tmp = path.with_name(f".{FILE_NAME}.{os.getpid()}.tmp")
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    os.chmod(path, 0o600)


class SecretEnv(Mapping[str, str]):
    """给联网后端用的“环境”：先查 ``os.environ``，再查控制台保存的密钥。只读，不改 ``os.environ``。"""

    def __getitem__(self, key: str) -> str:
        v = lookup(key)
        if v is None:
            raise KeyError(key)
        return v

    def __iter__(self) -> Iterator[str]:
        return iter({*os.environ, *load()})

    def __len__(self) -> int:
        return len({*os.environ, *load()})


__all__ = ["SecretEnv", "check_name", "check_value", "delete", "load", "lookup", "put", "saved_names", "secrets_path",
           "status"]
