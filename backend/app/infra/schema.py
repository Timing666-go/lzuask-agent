from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.common.models import Base
from app.modules.admin import models as _admin_models  # noqa: F401
from app.modules.attachment import models as _attachment_models  # noqa: F401
from app.modules.auth import models as _auth_models  # noqa: F401
from app.modules.conversation import models as _conversation_models  # noqa: F401
from app.modules.image import models as _image_models  # noqa: F401
from app.modules.memory import models as _memory_models  # noqa: F401
from app.modules.project.catalog import seed_public_catalog
from app.modules.proposal import models as _proposal_models  # noqa: F401
from app.rag import models as _rag_models  # noqa: F401


async def ensure_schema(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        # Serialize initialization and additive upgrades across app processes.
        await conn.execute(text("SELECT pg_advisory_xact_lock(37017049)"))
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("""
            ALTER TABLE users
                ADD COLUMN IF NOT EXISTS role VARCHAR(16) NOT NULL DEFAULT 'user',
                ADD COLUMN IF NOT EXISTS status VARCHAR(16) NOT NULL DEFAULT 'active',
                ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS purge_retry_at TIMESTAMPTZ
        """))
        await conn.execute(text("""
            ALTER TABLE attachments
                ADD COLUMN IF NOT EXISTS parse_profile TEXT NOT NULL DEFAULT 'local',
                ADD COLUMN IF NOT EXISTS job_attempts INTEGER NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS job_lease_until TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS index_key VARCHAR(96),
                ADD COLUMN IF NOT EXISTS cleaned_at TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS phase VARCHAR(24),
                ADD COLUMN IF NOT EXISTS next_attempt_at TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS retry_base_attempt INTEGER NOT NULL DEFAULT 0
        """))
        await conn.execute(text("""
            ALTER TABLE conversations ADD COLUMN IF NOT EXISTS module VARCHAR(16) NOT NULL DEFAULT 'ask'
        """))
        await conn.execute(text("""
            ALTER TABLE conversation_turns
                ADD COLUMN IF NOT EXISTS client_turn_id VARCHAR(36),
                ADD COLUMN IF NOT EXISTS attempt_id VARCHAR(32),
                ADD COLUMN IF NOT EXISTS attempt_expires_at TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS request_snapshot JSONB,
                ADD COLUMN IF NOT EXISTS workflow_result JSONB
        """))
        # 旧版本用独立的向量索引任务标记可回顾轮次。只迁移仍有效的版本，保留用户停用记忆的选择。
        if await conn.scalar(text("SELECT to_regclass('user_memory_episodes') IS NOT NULL")):
            await conn.execute(text("""
                UPDATE conversation_turns AS t
                SET request_snapshot = COALESCE(t.request_snapshot, '{}'::jsonb) ||
                    '{"teacher_history_enabled": true}'::jsonb
                FROM user_memory_episodes AS e
                WHERE t.id = e.turn_id AND t.attempt_id = e.episode_id AND t.status = 'answered'
                    AND NOT (COALESCE(t.request_snapshot, '{}'::jsonb) ? 'teacher_history_enabled')
            """))
        await conn.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_conv_client_turn_id
                ON conversation_turns (conversation_id, client_turn_id)
        """))
        await conn.execute(text("""
            ALTER TABLE project_opportunities
                ADD COLUMN IF NOT EXISTS document_id VARCHAR(64) REFERENCES project_documents(document_id),
                ADD COLUMN IF NOT EXISTS project_code VARCHAR(80),
                ADD COLUMN IF NOT EXISTS project_level VARCHAR(20),
                ADD COLUMN IF NOT EXISTS year INTEGER,
                ADD COLUMN IF NOT EXISTS guide_status VARCHAR(20),
                ADD COLUMN IF NOT EXISTS page_start INTEGER,
                ADD COLUMN IF NOT EXISTS page_end INTEGER,
                ADD COLUMN IF NOT EXISTS guide_fields JSONB
        """))
        await seed_public_catalog(conn)
