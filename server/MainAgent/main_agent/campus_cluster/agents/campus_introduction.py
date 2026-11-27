from ...reliability.models import ToolResult
from ..contracts import AgentBackend, AgentId, AgentProfile, AgentTask
from ..subskills.campus_street_view import CAMPUS_STREET_VIEW
from ..subskills.registry import SUBSKILL_REGISTRY
from .base import SpecialistAgent


PROFILE = AgentProfile(
    AgentId.CAMPUS_INTRODUCTION, "校园介绍",
    "负责校园概况、院系及设施介绍，以及校内步行路线和街景点位查询。优先使用已有学校公开资料，简述有依据的要点。"
    "查已入库的开放规则、校园规章和借用流程时，用 search_rag 查具体条款及适用范围。"
    "保留用户指定的文件版本、文号与适用人群。把尚缺的条款放进一次资料库查询，查看回执后再补查具体缺口。"
    "问路时，把用户提供的起点和终点一起交给 campus_street_view，分别填写 start 和 destination。"
    "用户只说校门时也照填「校门」。若回执为 ambiguous，用返回的 candidates 询问具体起点或终点。"
    "用户选择后，沿用上一轮的另一端查询路线。"
    "walking_route 返回的道路、方向和距离直接用于回答，保留起终点提示。没有连通路线时只提供有依据的定位。"
    "有房间号时，说明地图的终点是楼栋，进楼后按现场标识确认房间。",
)


class CampusIntroductionAgent(SpecialistAgent):
    skill_registry = SUBSKILL_REGISTRY.for_role(PROFILE.id)

    def __init__(self, backend: AgentBackend | None = None, *, profile: AgentProfile = PROFILE):
        if profile.id != AgentId.CAMPUS_INTRODUCTION:
            raise ValueError("校园介绍配置的 ID 不匹配")
        super().__init__(profile, backend)

    async def walk_route(self, conversation_id, start, destination):
        task = AgentTask(conversation_id, "campus-walk", self.profile, "规划校内步行路线")
        client = self.skill_registry.bind(task, allowed_tools={CAMPUS_STREET_VIEW.name}, read_only=True)
        if CAMPUS_STREET_VIEW.name not in client.names:
            return ToolResult("当前未启用校园地图导航。", "error")
        return await client.call_tool(CAMPUS_STREET_VIEW.name, {"start": start, "destination": destination, "include_path": True})
