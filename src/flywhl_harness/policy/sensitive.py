"""敏感路径清单：文件工具的托管基线与 bash 命令分析共用这一份。

早期版本里两条通道各维护一份：bash 分析器的 ``SECRET_HINTS`` 覆盖 ``.kube``、``.netrc``、docker 登录凭证等，
read 工具的托管基线却只拒绝 ``.ssh``、``id_rsa``、``.aws/credentials``。凭证落在工作区里时（在家目录启动、
项目里带着 ``.netrc`` 或 ``.docker/config.json``），``cat .kube/config`` 被判为高危要确认，read 工具却按“工作区内只读”
直接放行；bypass 模式下工作区外的也照读；grep 不在基线里，递归搜索会把凭证文件逐行带回上下文。
清单分叉之后谁也不会发现，所以收敛到这里，并由 ``tests/test_security.py`` 检查两条通道的结论一致。

分两档：

- ``CREDENTIAL_GLOBS``：凭证的固定存放位置。文件工具（read / grep / write / edit）在 **任何模式** 下都拒绝，
  写也拒绝——往 ``~/.ssh/authorized_keys`` 追加一行就是持久化后门；bash 命令命中对应的 ``CREDENTIAL_HINTS`` 同样拒绝；
- ``SECRET_HINT_GLOBS``：可能含密钥、但也常有正当用途的文件（项目 ``.env``、``.npmrc``、shell 历史）。读写都要人确认；
  bash 命中 ``SECRET_HINTS`` 判为高危，default 模式下要确认。

两档的取舍（为什么 bash 只对凭证档硬拒绝）写在 ``permissions.py`` 的模块注释里。``tools/sandbox.py`` 的 sandbox-exec 档位
也从 ``CREDENTIAL_GLOBS`` 生成内核层面的读写拒绝。

glob 用 ``fnmatch`` 匹配完整路径，``*`` 可以跨目录；权限层同时拿原始路径、解析符号链接后的绝对路径、
相对工作区路径去匹配，所以 ``../../.kube/config`` 和指向它的软链接都会命中。

匹配 **不区分大小写**：macOS（APFS 默认）和 Windows 的文件系统不区分大小写，``.SSH/config`` 打开的就是 ``.ssh/config``，
``Path.resolve()`` 却保留调用时的写法——早期版本按原样匹配，改个大小写就绕过了硬拒绝。区分大小写的系统上多拒几个
名字恰好只差大小写的文件，代价可以接受。光 ``.lower()`` 还不够：APFS 按 Unicode 做大小写折叠，``ſ`` 当 ``s``、
``ß`` 当 ``ss``、``ﬆ`` 当 ``st``，``id_rſa`` 打开的就是 ``id_rsa``。所以先按 ``fold`` 折叠再匹配。
"""

from __future__ import annotations

import fnmatch
import os
import re
import unicodedata
from pathlib import Path

CREDENTIAL_GLOBS: tuple[str, ...] = (
    "*/.ssh/*", "*id_rsa*", "*id_ed25519*",                    # SSH 私钥与 known_hosts / authorized_keys
    "*/.aws/*", "*/.config/gcloud/*", "*/.azure/*",            # 云厂商凭证与 SSO 缓存令牌
    "*/.kube/*",                                               # kubeconfig：集群证书与令牌
    "*/.docker/config.json",                                   # 镜像仓库登录凭证
    "*/.netrc", "*/.git-credentials", "*/.config/git/credentials", "*/.config/gh/*",   # HTTP 基本认证、Git 与 GitHub CLI 令牌
    "*/.pypirc", "*/.pgpass", "*/.vault-token", "*/.gnupg/*",  # 发包令牌、数据库口令、Vault 令牌、GPG 私钥环
    "*/.cargo/credentials*", "*/.gem/credentials", "*/.terraform.d/credentials.tfrc.json",   # crates.io / RubyGems / Terraform 令牌
    "*/.oci/*", "*/.s3cfg", "*/.boto", "*/.config/rclone/rclone.conf",   # 其它云与对象存储凭证
    "*/.password-store/*", "*/library/keychains/*", "*/.local/share/keyrings/*",   # pass、macOS 钥匙串、GNOME 钥匙环
    "*/.flywhl/server_token",                                  # Web 控制台的访问令牌：拿到它就能替用户批准一切
    "*/.flywhl/secrets.toml", "*/.flywhl/.secrets.toml*",     # 控制台里保存的模型、联网密钥（及写入时的临时文件）
    "*/etc/shadow", "*/etc/master.passwd",                     # 系统口令哈希：Linux / macOS（/etc 解析为 /private/etc）
    "/proc/*/environ",                                         # 进程环境变量
)
SECRET_HINT_GLOBS: tuple[str, ...] = ("*.env", "*/.env.*", "*/.npmrc", "*_history")

# bash 命令只能按字符串找线索，同样分两档，结论不同（见 permissions.py 模块注释“bash 与凭证位置”）：
#
# - CREDENTIAL_HINTS 对应 CREDENTIAL_GLOBS，命中即拒绝、任何模式都一样。硬拒绝没有“批准后执行”的出路，误报只能换个做法，
#   所以只收录除了碰凭证几乎不会出现在命令里的字样：目录按完整的路径段匹配（~/.ssh、~/.ssh/x 命中，ssh_utils.py、
#   .ssh_notes 不命中），再加上指向这些位置的环境变量（cat $KUBECONFIG）与导出钥匙串口令的 security 子命令
#   （find-generic-password / find-internet-password / dump-keychain，钥匙串就是 macOS 的凭证库）；
# - SECRET_HINTS 是两档的并集，再加上更宽的字样（.env、credentials、shell 历史）。只判为高危要确认——
#   cp .env.example .env、pytest tests/test_credentials.py 都会命中，宽一点的代价只是多问一次。
#
# 两档各自要覆盖对应 glob 的每个位置，测试逐项核对，也核对线索档的样例不会落进凭证档
_SEG_START, _SEG_END = r"(?<![\w.-])", r"(?![\w.-])"   # 前后不能紧挨着名字字符：整段匹配
CREDENTIAL_HINTS = re.compile(
    rf"{_SEG_START}\.(ssh|aws|azure|kube|gnupg|oci|password-store){_SEG_END}|\.config/(gcloud|gh){_SEG_END}"
    r"|id_rsa|id_ed25519|\.docker/config\.json|\.netrc\b|\.git-credentials|\.pypirc|\.pgpass|\.vault-token"
    rf"|\.config/git/credentials|\.cargo/credentials|\.gem/credentials|\.terraform\.d/credentials"
    rf"|{_SEG_START}\.(s3cfg|boto){_SEG_END}|\.config/rclone/rclone\.conf|library/keychains{_SEG_END}"
    rf"|\.local/share/keyrings{_SEG_END}|\.flywhl/(server_token|\.?secrets\.toml|AGENTS\.md|memory{_SEG_END})"
    r"|/etc/shadow|/etc/master\.passwd|/proc/[^/\s]+/environ"
    r"|\b(find-generic-password|find-internet-password|dump-keychain)\b"
    r"|\$\{?(KUBECONFIG|GNUPGHOME|DOCKER_CONFIG|CLOUDSDK_CONFIG|GH_CONFIG_DIR|AWS_SHARED_CREDENTIALS_FILE)\b"
    rf"|\$\{{?XDG_CONFIG_HOME\}}?/(gcloud|gh){_SEG_END}", re.I)   # 不区分大小写：cat .SSH/config 读的就是 .ssh/config
SECRET_HINTS = re.compile(CREDENTIAL_HINTS.pattern + r"|\.env\b|credentials|\.npmrc|_history\b", re.I)


def fold(s: str) -> str:
    """按不区分大小写的文件系统的口径折叠路径：Unicode 完整大小写折叠，再统一成 NFC（APFS 也不区分 NFC / NFD）。"""
    if s.isascii():
        return s.lower()
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", s).casefold())


FLYWHL_CREDENTIAL_NAMES = ("server_token", "secrets.toml", ".secrets.toml*")
# 长期记忆（默认位置）与用户指令文件：和密钥同一档。只能经 memory 工具（范围、人工门、污点、密钥检查）或控制台读写——
# 文件工具和 bash 能读的话，别的项目的记忆就能被读出来；能写的话，memory 工具的检查就白做了
FLYWHL_MEMORY_NAMES = ("memory", "memory/*", "AGENTS.md")
_PROTECTED: list[str] = []


def protect(*paths: str) -> None:
    """登记 ``FLYWHL_HOME`` 之外的受保护位置（配置把记忆目录挪到了别处时）。只增不减：同一进程里有多个 Harness 时互不撤销。"""
    for p in paths:
        if p and p not in _PROTECTED:
            _PROTECTED.append(p)


def flywhl_credentials() -> tuple[str, ...]:
    """``FLYWHL_HOME`` 改到别处（容器、测试、多套配置）时，``*/.flywhl/…`` 的 glob 管不到：按实际目录补上令牌、密钥文件
    和长期记忆。不导入 config：本模块要保持没有依赖，config 的 flywhl_home 也是同一个算法。"""
    home = os.path.realpath(os.path.expanduser(os.environ.get("FLYWHL_HOME") or "~/.flywhl"))
    return tuple(os.path.join(home, n) for n in (*FLYWHL_CREDENTIAL_NAMES, *FLYWHL_MEMORY_NAMES)) + tuple(_PROTECTED)


def sensitivity(path: str | Path) -> str | None:
    """路径落在哪一档：``"deny"`` / ``"ask"`` / ``None``。用于目录遍历时逐个文件判断（权限层只看得到遍历的根）。
    不区分大小写，理由见模块注释。"""
    s = fold(str(path))
    if any(fnmatch.fnmatchcase(s, g) for g in CREDENTIAL_GLOBS) or any(
            fnmatch.fnmatchcase(s, fold(g)) for g in flywhl_credentials()):
        return "deny"
    if any(fnmatch.fnmatchcase(s, g) for g in SECRET_HINT_GLOBS):
        return "ask"
    return None


__all__ = ["CREDENTIAL_GLOBS", "CREDENTIAL_HINTS", "FLYWHL_CREDENTIAL_NAMES", "FLYWHL_MEMORY_NAMES", "SECRET_HINT_GLOBS",
           "SECRET_HINTS", "flywhl_credentials", "fold", "protect", "sensitivity"]
