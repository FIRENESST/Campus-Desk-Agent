import json
import unittest
from importlib.util import find_spec
from unittest.mock import AsyncMock
from uuid import uuid4

if not find_spec("psycopg"):
    raise unittest.SkipTest("创意工坊需要云端 PostgreSQL 依赖")

from main_agent.campus_cluster.contracts import AgentId, AgentTask
from main_agent.cloud.errors import ServiceError
from main_agent.cloud.runner import PLUGIN_COMMAND, CampusRunner, ExecutionContext
from main_agent.cloud.workshop import Manifest, design_plugin
from main_agent.core import Message
from test_cloud import CloudPostgresTestCase


SPEC = {"name": "我的笔记", "description": "把笔记整理为待办。", "instructions": "保留时间并列出待办。",
        "example": "明天交作业。", "mode": "writing", "tools": []}


class WorkshopModel:
    def __init__(self):
        self.offered = []
        self.reviews = []

    async def complete_json(self, messages):
        if "插件设计器" in messages[0].content:
            return Message("assistant", json.dumps(SPEC, ensure_ascii=False))
        review = json.loads(messages[-1].content)
        self.reviews.append(review)
        return Message("assistant", json.dumps({
            "rule_checks": [{"rule_id": rule["id"], "status": "pass", "reason": "按用户笔记整理"}
                            for rule in review["rules"]],
            "claims": [], "issues": [],
        }))

    async def complete(self, messages, tools):
        self.offered.append([tool.name for tool in tools])
        return Message("assistant", "待办：明天交作业。")


class WorkshopDesignTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_unknown_or_writing_tools_and_repairs_invalid_design(self):
        for tools in [["campus_action"], ["search_rag"], ["shell"]]:
            with self.assertRaises(ValueError):
                Manifest.model_validate({**SPEC, "tools": tools})
        model = AsyncMock()
        model.complete_json.side_effect = [Message("assistant", "{}"), Message("assistant", json.dumps(SPEC))]
        self.assertEqual((await design_plugin(model, "整理笔记")).name, SPEC["name"])
        model.complete_json.side_effect = [Message("assistant", '{"unsupported":"需要一个定时任务。"}')]
        with self.assertRaises(ServiceError) as error:
            await design_plugin(model, "后台自动重复")
        self.assertEqual(error.exception.code, "unsupported_plugin")
        self.assertIsNone(PLUGIN_COMMAND.fullmatch("请介绍一下创意工坊的插件"))

    async def test_role_and_read_only_scope_survive_narrowing(self):
        model = WorkshopModel()
        runner = CampusRunner.with_model(model)
        ctx = ExecutionContext(uuid4(), uuid4(), uuid4(), uuid4(), "测试", (), ())
        agent = runner.cluster_factory(ctx).registry.get(AgentId.CAMPUS_INTRODUCTION)
        task = AgentTask(str(ctx.conversation_id), "test", agent.profile, "给一个建议")
        denied = await agent.backend.run_read_only(task, ["campus_action"])
        self.assertEqual(denied.status.value, "needs_configuration")
        await agent.backend.run_read_only(task, ["campus_street_view"])
        self.assertEqual(model.offered, [["campus_street_view"]])
        await agent.backend.run_read_only(task, [])
        self.assertEqual(model.offered[-1], [])


class WorkshopIntegrationTests(CloudPostgresTestCase):
    def extra_app_arguments(self):
        self.model = WorkshopModel()
        return {"workshop_model": self.model}

    async def test_personal_draft_preview_enabled_chat_and_other_owner(self):
        owner, _ = await self.account("workshop_owner")
        other, _ = await self.account("workshop_other")
        base = "/v1/workshop/plugins"
        headers = {**owner, "Idempotency-Key": str(uuid4())}
        data = {"brief": "整理我的笔记"}
        response = await self.client.post(base, headers=headers, json=data)
        self.assertEqual(response.status_code, 201, response.text)
        plugin = response.json()
        path = base + "/" + plugin["id"]
        self.assertFalse(plugin["enabled"])
        self.assertEqual((await self.client.post(base, headers=headers, json=data)).json()["id"], plugin["id"])
        self.assertEqual((await self.client.get(base, headers=other)).json()["items"], [])
        self.assertEqual((await self.client.get(path, headers=other)).status_code, 404)
        self.assertEqual((await self.client.get(base + "?enabled=1", headers=owner)).json()["items"], [])
        self.assertEqual((await self.client.patch(path, headers=other, json={"enabled": True})).status_code, 404)
        self.assertEqual((await self.client.delete(path, headers=other)).status_code, 404)
        _, conversation = await self.conversation(owner)
        _, other_chat = await self.conversation(other)
        self.worker.runner = CampusRunner.with_model(self.model, workshop=self.app.state.workshop)

        async def finish(submission, auth):
            self.assertEqual(submission.status_code, 202, submission.text)
            await self.worker.process(await self.store.claim())
            run = (await self.client.get("/v1/runs/" + submission.json()["id"], headers=auth)).json()
            self.assertEqual(run["status"], "succeeded", run)
            return run

        command = "/插件「我的笔记」 明天交作业"
        result = await finish(await self.submit(owner, conversation, command), owner)
        self.assertEqual(result["result_status"], "needs_input")
        preview = await self.client.post(path + "/preview", headers={**owner, "Idempotency-Key": str(uuid4())},
                                         json={"query": "明天交作业"})
        run = await finish(preview, owner)
        self.assertEqual(run["messages"][-1]["content"], "待办：明天交作业。")
        self.assertEqual(run["steps"][0]["agent_id"], "information_search")
        self.assertEqual(self.model.offered, [[]])
        self.assertTrue(any(item["id"] == "workshop-input" and item["content"] == "明天交作业"
                            for item in self.model.reviews[-1]["evidence"]))
        self.assertEqual((await self.client.get("/v1/runs/" + run["id"], headers=other)).status_code, 404)
        await self.client.patch(path, headers=owner, json={"enabled": True})
        self.assertEqual((await self.client.get(base + "?enabled=1", headers=owner)).json()["items"],
                         [{"id": plugin["id"], "name": plugin["name"]}])
        result = await finish(await self.submit(owner, conversation, command), owner)
        self.assertEqual(result["result_status"], "completed")
        result = await finish(await self.submit(other, other_chat, command), other)
        self.assertEqual(result["result_status"], "needs_input")
        await self.client.patch(path, headers=owner, json={"enabled": False})
        result = await finish(await self.submit(owner, conversation, command), owner)
        self.assertEqual(result["result_status"], "needs_input")
        self.assertEqual((await self.client.delete(path, headers=owner)).status_code, 204)
        self.assertFalse((await self.client.get(base, headers=owner)).json()["items"])
