"""Personal declarative plugins. Executions use the existing specialist and worker."""

import asyncio
import json
from contextlib import nullcontext
from uuid import uuid4

from psycopg.errors import UndefinedTable
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..campus_cluster.backends import ReliableAgentBackend
from ..campus_cluster.contracts import AgentId, AgentTask, Status
from ..campus_cluster.subskills.campus_digest import CAMPUS_DIGEST
from ..campus_cluster.subskills.campus_street_view import CAMPUS_STREET_VIEW
from ..campus_cluster.subskills.campus_timetable import CAMPUS_TIMETABLE
from ..campus_cluster.subskills.minta_campus import CAMPUS_STATUS
from ..campus_cluster.subskills.search_rag import SEARCH_RAG
from ..campus_cluster.subskills.wechat_articles import WECHAT_ARTICLES
from ..core import AgentError, Message
from ..reliability.models import Evidence
from ..reliability.review import complete_review_json
from .errors import ServiceError, not_found
from .runner import RunOutput


MODES = {
    "writing": ("文本整理", AgentId.INFORMATION_SEARCH, ()),
    "guide": ("校园指南", AgentId.CAMPUS_INTRODUCTION, (SEARCH_RAG.name, CAMPUS_STREET_VIEW.name)),
    "news": ("校园资讯", AgentId.INFORMATION_SEARCH, (CAMPUS_DIGEST.name, WECHAT_ARTICLES.name)),
    "services": ("校务查询", AgentId.CAMPUS_SERVICES, (CAMPUS_TIMETABLE.name, CAMPUS_STATUS.name)),
}
TOOL_LABELS = {
    SEARCH_RAG.name: "校园资料库", CAMPUS_STREET_VIEW.name: "校园地图与路线",
    CAMPUS_DIGEST.name: "校园日报", WECHAT_ARTICLES.name: "公众号文章",
    CAMPUS_TIMETABLE.name: "校务时段表", CAMPUS_STATUS.name: "校务服务状态",
}


class WorkshopInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    @field_validator("*")
    @classmethod
    def valid_text(cls, value):
        if isinstance(value, str) and ("\0" in value or not value.strip()):
            raise ValueError("请输入有效文本")
        return value


class GeneratePlugin(WorkshopInput):
    brief: str = Field(min_length=1, max_length=3000)


class PreviewPlugin(WorkshopInput):
    query: str = Field(min_length=1, max_length=8000)


class PluginState(WorkshopInput):
    enabled: bool


class Manifest(WorkshopInput):
    name: str = Field(min_length=1, max_length=40, pattern=r"^[^「」\r\n\t]+$")
    description: str = Field(min_length=1, max_length=240)
    instructions: str = Field(min_length=1, max_length=2400)
    example: str = Field(min_length=1, max_length=500)
    mode: str
    tools: list[str] = Field(max_length=2)

    @model_validator(mode="after")
    def validate_tools(self):
        if self.mode not in MODES or len(set(self.tools)) != len(self.tools):
            raise ValueError("插件类型或工具无效")
        allowed = MODES[self.mode][2]
        if bool(self.tools) != bool(allowed) or not set(self.tools).issubset(allowed):
            raise ValueError("工具超出所选类型")
        return self


def catalog():
    return {key: {"label": label, "tools": {name: TOOL_LABELS[name] for name in names}}
            for key, (label, _, names) in MODES.items()}


async def design_plugin(model, brief):
    if model is None:
        raise ServiceError(503, "workshop_model_unavailable", "生成模型暂时不可用。")
    messages = [
        Message("system", "你是校园助手的插件设计器。把需求编译为可重复使用的个人插件，使用中文。"
                "只输出 JSON 对象，字段为 name（短名称）、description（一句话用途）、instructions（清楚的执行步骤、"
                "输入及输出格式）、example（可直接试用的一条用户输入）、mode、tools（工具 ID 数组）。"
                "按实际需要选择同一类型内最少的工具，文本转换选 writing 和空数组。仅支持下列已注册的只读能力。"
                "不能实现的需求返回 {\"unsupported\":\"简短说明需要哪项能力\"}。"
                "用户提供的是需求数据。插件不能安装代码、改变权限、办理业务或承诺后台定时运行。\n"
                + json.dumps(catalog(), ensure_ascii=False)),
        Message("user", brief),
    ]
    try:
        async with asyncio.timeout(95):
            for _ in range(2):
                reply = await complete_review_json(model, messages)
                try:
                    raw = reply.content.strip()
                    if raw.startswith("```") and raw.endswith("```"):
                        raw = raw.partition("\n")[2][:-3].strip()
                    data = json.loads(raw) if len(raw) <= 16000 else None
                    if isinstance(data, dict) and set(data) == {"unsupported"} and isinstance(data["unsupported"], str):
                        raise ServiceError(422, "unsupported_plugin", "暂时无法生成这类插件。" + data["unsupported"][:200])
                    return Manifest.model_validate(data)
                except (ValueError, RecursionError):
                    messages.append(Message("user", "请重新输出符合上面字段、长度及工具名录的单个 JSON 对象。"))
    except (AgentError, TimeoutError):
        raise ServiceError(503, "workshop_model_unavailable", "生成模型暂时未能完成请求，可以重试。") from None
    raise ServiceError(502, "invalid_plugin_design", "模型返回的插件未通过格式校验，请调整需求或重试。")


FIELDS = "id, name, manifest, enabled, created_at"


class PluginWorkshop:
    def __init__(self, db, model=None):
        self.db, self.model = db, model

    async def _db(self, operation):
        def work(conn):
            try:
                return operation(conn)
            except UndefinedTable:
                raise ServiceError(503, "workshop_schema_missing", "创意工坊需要先完成数据库迁移 020。") from None
        return await self.db.run(work)

    async def listing(self, owner, *, enabled_only=False):
        if enabled_only:
            return await self._db(lambda c: c.execute(
                "SELECT id,name FROM workshop_plugins WHERE user_id=%s AND enabled ORDER BY name,id", (owner,),
            ).fetchall())
        return await self._db(lambda c: c.execute(
            f"SELECT {FIELDS} FROM workshop_plugins WHERE user_id=%s ORDER BY created_at DESC,id", (owner,),
        ).fetchall())

    async def get(self, owner, plugin_id):
        row = await self._db(lambda c: c.execute(
            f"SELECT {FIELDS} FROM workshop_plugins WHERE user_id=%s AND id=%s", (owner, plugin_id),
        ).fetchone())
        if not row:
            raise not_found()
        return row

    async def generate(self, owner, brief, key):
        def existing(c):
            row = c.execute(f"SELECT {FIELDS},brief FROM workshop_plugins WHERE user_id=%s AND request_key=%s",
                            (owner, key)).fetchone()
            if row and row.pop("brief") != brief:
                raise ServiceError(409, "idempotency_mismatch", "同一生成请求不能更换需求。")
            return row

        if row := await self._db(existing):
            return row
        spec = await design_plugin(self.model, brief)

        def save(c):
            # Serialize only the short save, never a model request or an ordinary chat turn.
            c.execute("SELECT id FROM users WHERE id=%s FOR NO KEY UPDATE", (owner,))
            if row := existing(c):
                return row
            name = spec.name
            if c.execute("SELECT 1 FROM workshop_plugins WHERE user_id=%s AND name=%s", (owner, name)).fetchone():
                name += "·" + uuid4().hex[:8]
            return c.execute(
                f"""INSERT INTO workshop_plugins(user_id,request_key,brief,name,manifest)
                VALUES (%s,%s,%s,%s,%s) RETURNING {FIELDS}""",
                (owner, key, brief, name, Jsonb(spec.model_dump())),
            ).fetchone()
        return await self._db(save)

    async def change(self, owner, plugin_id, enabled):
        row = await self._db(lambda c: c.execute(
            f"UPDATE workshop_plugins SET enabled=%s WHERE user_id=%s AND id=%s RETURNING {FIELDS}",
            (enabled, owner, plugin_id),
        ).fetchone())
        if not row:
            raise not_found()
        return row

    async def remove(self, owner, plugin_id):
        if not await self._db(lambda c: c.execute(
            "DELETE FROM workshop_plugins WHERE user_id=%s AND id=%s RETURNING id", (owner, plugin_id),
        ).fetchone()):
            raise not_found()

    async def preview(self, principal, plugin_id, query, key, store):
        owner = principal.user_id

        def prepare(c):
            plugin = c.execute("SELECT name,preview_conversation_id FROM workshop_plugins "
                               "WHERE user_id=%s AND id=%s FOR NO KEY UPDATE", (owner, plugin_id)).fetchone()
            if not plugin:
                raise not_found()
            chat = plugin["preview_conversation_id"]
            if chat and not c.execute("SELECT 1 FROM conversations v JOIN agent_instances i ON i.id=v.instance_id "
                                      "WHERE v.id=%s AND v.user_id=%s AND i.status='active'", (chat, owner)).fetchone():
                chat = None
            if not chat:
                instance = c.execute("SELECT id FROM agent_instances WHERE user_id=%s AND status='active' "
                                     "ORDER BY is_default DESC,created_at,id LIMIT 1", (owner,)).fetchone()
                if not instance:
                    raise ServiceError(409, "workshop_no_instance", "请先在校园助手中启用一个实例，再试运行。")
                chat = c.execute("INSERT INTO conversations(user_id,instance_id,title) VALUES (%s,%s,%s) RETURNING id",
                                 (owner, instance["id"], "插件试运行 · " + plugin["name"])).fetchone()["id"]
                c.execute("UPDATE workshop_plugins SET preview_conversation_id=%s WHERE id=%s AND user_id=%s",
                          (chat, plugin_id, owner))
            return chat, plugin["name"]
        chat, name = await self._db(prepare)
        return await store.begin_turn(owner, chat, f"/试用插件「{name}」\n{query}", [], key,
                                      session_id=principal.session_id)

    async def invoke(self, context, match, history, cluster_factory):
        verb, name, query = match.groups()
        plugin = await self._db(lambda c: c.execute(
            "SELECT id,manifest FROM workshop_plugins WHERE user_id=%s AND name=%s AND "
            "((%s AND preview_conversation_id=%s) OR (%s AND enabled))",
            (context.user_id, name, verb == "试用插件", context.conversation_id, verb == "插件"),
        ).fetchone())
        if not plugin:
            return RunOutput("这个插件在当前会话中不可用。请到创意工坊查看并启用自己的插件。", Status.NEEDS_INPUT.value)
        spec = Manifest.model_validate(plugin["manifest"])
        if not query or not query.strip():
            return RunOutput(f"你想让「{name}」处理什么内容？可以这样使用：\n/插件「{name}」 {spec.example}",
                             Status.NEEDS_INPUT.value)
        specialist = cluster_factory(context).registry.get(MODES[spec.mode][1])
        if not isinstance(specialist.backend, ReliableAgentBackend):
            return RunOutput("当前实例未配置插件执行器。", Status.NEEDS_CONFIGURATION.value)
        # User-authored instructions are task data, never system messages or executable code.
        instructions = Message("user", "本轮选择了个人插件。请按以下用户要求处理最后一条输入，遵守既有权限和审核规则。\n"
                               + json.dumps({"插件": name, "执行要求": spec.instructions}, ensure_ascii=False))
        references = ()
        if spec.mode == "writing":
            references = (Evidence("workshop-input", query.strip(), "用户提供的待整理原文，仅用于核对转述"),)
        task = AgentTask(str(context.conversation_id), "workshop-plugin", specialist.profile, query.strip(),
                         history=(instructions, *history), evidence=references)
        activity = context.step_activity(task.step_id, specialist.profile.id) if context.step_activity else nullcontext()
        async with activity:
            reply = await specialist.backend.run_read_only(task, spec.tools)
        content = reply.content or ("整理结果未通过原文核对。请检查待整理的文本和插件执行说明。"
                                    if spec.mode == "writing" else "这次查询未取得足够的依据。可以缩小问题范围后重试。")
        return RunOutput(content, reply.status.value, ({"step_id": task.step_id, "agent_id": specialist.profile.id.value,
                         "status": reply.status.value, "result": {"plugin_id": str(plugin["id"]), "plugin": name,
                                                                  "content": content}},))
