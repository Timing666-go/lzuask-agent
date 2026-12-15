"""由本机部署用户为已有数据库指定首位管理员。"""

import argparse
import asyncio
import getpass

from sqlalchemy import delete, select, text

from app.core.security import hash_password
from app.infra.database import AsyncSessionFactory, close_database
from app.modules.admin.service import audit
from app.modules.auth.models import User, UserSession
from app.modules.auth.service import ACCOUNT_ADMIN_LOCK_SQL


async def bootstrap(user_id: str) -> None:
    try:
        async with AsyncSessionFactory.begin() as session:
            await session.execute(text(ACCOUNT_ADMIN_LOCK_SQL))
            if await session.scalar(select(User.user_id).where(User.role == "admin", User.status == "active").limit(1)):
                raise SystemExit("已有启用的管理员。请使用管理台维护其他管理员。")
            user = await session.scalar(select(User).where(User.user_id == user_id, User.status == "active").with_for_update())
            if user is None:
                raise SystemExit("找不到该启用账号。")
            password = getpass.getpass("请设置管理员的新密码（至少 12 位）：")
            if len(password.strip()) < 12 or len(password) > 200:
                raise SystemExit("管理员密码须为 12 至 200 位。")
            user.password_hash = await asyncio.to_thread(hash_password, password)
            user.role = "admin"
            user.must_change_password = False
            await session.execute(delete(UserSession).where(UserSession.user_id == user_id))
            audit(session, "local-bootstrap", "", "user.bootstrap_admin", user_id)
        print(f"管理员已设置：{user_id}。请用该账号重新登录。")
    finally:
        await close_database()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("user_id", help="明确指定 PostgreSQL 中已有账号的 user_id")
    asyncio.run(bootstrap(parser.parse_args().user_id))
