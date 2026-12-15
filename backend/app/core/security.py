import secrets
import time
from collections import defaultdict, deque

from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher

from app.core.exceptions import AppError

try:
    from pwdlib.hashers.bcrypt import BcryptHasher
except Exception as exc:  # pragma: no cover - 依赖缺失时给出可执行的提示
    raise RuntimeError(
        "缺少 bcrypt 依赖，旧账号（bcrypt 哈希）将无法登录。"
        "请在 backend 目录执行 `uv sync`（依赖声明为 pwdlib[argon2,bcrypt]）。"
    ) from exc

# 新密码一律用 Argon2（current_hasher = 序列里第一个）。
#
# 第二个 BcryptHasher 是为了兼容旧版 Go 后端写进 app.sqlite3 的 bcrypt 哈希：
# 那批账号是用户真实在用的口令，bcrypt 无法离线转成 Argon2（单向），
# 所以只能"认它、并在登录成功时顺手升级"（见 verify_and_update_password）。
# 去掉它 = 迁移后所有老账号密码错误，等于把用户挡在门外。
_argon2_hasher = Argon2Hasher()
_password_hasher = PasswordHash((_argon2_hasher, BcryptHasher()))


def validate_new_password(password: str, role: str) -> None:
    minimum_length = 12 if role == "admin" else 6
    if len(password.strip()) < minimum_length:
        raise AppError(
            code="INVALID_ARGUMENT",
            message=f"新密码长度不能少于 {minimum_length} 位。",
            status_code=400,
        )


def hash_password(password: str) -> str:
    return _argon2_hasher.hash(password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    try:
        return _password_hasher.verify(plain_password, password_hash)
    except Exception:
        return False


def verify_and_update_password(
    plain_password: str,
    password_hash: str,
) -> tuple[bool, str | None]:
    """校验密码，必要时返回升级后的哈希。

    返回的第二个值非空表示"这次登录用的是旧格式（bcrypt）"，调用方应把它写回
    数据库 —— 之后就变成 Argon2 了，老格式会随着用户登录逐步自然淘汰。
    """
    try:
        return _password_hasher.verify_and_update(plain_password, password_hash)
    except Exception:
        return False, None


def generate_session_token() -> str:
    return secrets.token_urlsafe(32)


class SlidingWindowRateLimiter:
    """单用户滑动窗口限流器，防止脚本刷爆 LLM 预算"""

    def __init__(self, limit: int, window_seconds: int) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str) -> tuple[bool, int]:
        if self.limit <= 0:
            return True, 0
        now = time.monotonic()
        q = self._hits[key]
        cutoff = now - self.window_seconds
        while q and q[0] <= cutoff:
            q.popleft()
        if len(q) >= self.limit:
            retry_after = max(1, int(q[0] + self.window_seconds - now) + 1)
            return False, retry_after
        q.append(now)
        return True, 0
