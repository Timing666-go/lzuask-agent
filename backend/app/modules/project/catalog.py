from datetime import datetime, timedelta, timezone

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.modules.project.models import ProjectOpportunity

_CHINA_TIME = timezone(timedelta(hours=8))

# 小型公开资料底库。保留能回查的出处，公开合作消息和缺少窗口的榜单按实际状态展示。
CATALOG = (
    {
        "project_id": "shanghai-2026-new-energy-storage",
        "kind": "program_guide",
        "title": "上海市 2026 年新能源技术攻关项目指南 · 新型储能",
        "organization": "上海市科学技术委员会",
        "summary": "新能源技术攻关指南设有新型储能专题，可用作核对储能技术攻关方向与申报条件的参考。",
        "tags": ["新型储能", "智能储能", "固态电池", "新型电力系统"],
        "conditions": ["申报单位需为上海市的法人或非法人组织。", "提交须经申报单位网上审核，专题具体要求见原指南。"],
        "source_title": "上海市科学技术委员会关于发布2026年度关键技术研发计划“新能源技术攻关”项目申报指南的通知",
        "source_url": "https://www.shanghai.gov.cn/gwk/search/content/10c43a655f9c4ca9b21c5a29ebbc2b63",
        "source_excerpt": "指南征集内容包括：地热能综合利用、固态电池、新型储能、新型电力系统技术攻关等四个专题。",
        "published_at": datetime(2026, 9, 22, tzinfo=_CHINA_TIME),
        "closes_at": datetime(2026, 10, 22, 16, 30, tzinfo=_CHINA_TIME),
    },
    {
        "project_id": "lzu-lanfa-cooperation-2024",
        "kind": "framework_agreement",
        "title": "兰州大学管理学院与兰发集团院企合作",
        "organization": "兰州大学管理学院、兰发集团",
        "summary": "公开签约消息涉及业务培训、课题研究与人才培养等合作方向，可作为院企对接资料。",
        "tags": ["兰州大学", "产学研", "管理研究", "院企合作"],
        "conditions": ["公开信息为院企合作签约消息。", "具体课题、协议当前适用范围及参与方式需向相关单位核实。"],
        "source_title": "管理学院与兰发集团合作签约暨实习基地揭牌仪式举行",
        "source_url": "https://ms.lzu.edu.cn/xwzx/xyyw/content_12613",
        "source_excerpt": "力求在业务培训、课题研究、人才培养、实习实训等方面取得丰硕成果",
        "published_at": datetime(2024, 12, 5, tzinfo=_CHINA_TIME),
        "closes_at": None,
    },
    {
        "project_id": "jinan-2026-energy-storage-challenge",
        "kind": "enterprise_challenge",
        "title": "济南新能源装备揭榜挂帅 · 高性能储能电池研发及产业化",
        "organization": "济南市工业和信息化局、济南市新能源装备产业发展办公室",
        "summary": "新能源装备创新任务榜单包含高性能储能电池方向，涉及电池性能、安全和产业化应用。",
        "tags": ["储能电池", "智能储能", "电池安全", "新能源装备"],
        "conditions": ["公开榜单面向高校、科研机构、企业等创新主体。", "本条依据为榜单发布报道，具体窗口和任务指标需回查正式榜单。"],
        "source_title": "六大领域广发“英雄帖”！济南发布新能源装备领域“揭榜挂帅”榜单",
        "source_url": "https://innovation.jinan.gov.cn/col/col127084/art/2026/art_d117917517d24546a9cb6c9dd7946782.html",
        "source_excerpt": "高性能储能电池核心技术研发及产业化",
        "published_at": datetime(2026, 3, 24, tzinfo=_CHINA_TIME),
        "closes_at": None,
    },
)


async def seed_public_catalog(connection: AsyncConnection) -> None:
    await connection.execute(insert(ProjectOpportunity).on_conflict_do_nothing(index_elements=["project_id"]), CATALOG)
