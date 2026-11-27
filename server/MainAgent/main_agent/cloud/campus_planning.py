"""Review proposed campus actions before handing them to a specialist."""

import asyncio
import json
import re
import unicodedata
from datetime import datetime
from enum import Enum

from ..campus_cluster.action_plan import BOOKING_CONFIRMATIONS, CAMPUS_TIME_ZONE, CampusActionPlan
from ..campus_cluster.activity_time import campus_datetime
from ..campus_cluster.contracts import Status
from ..campus_cluster.subskills.campus_timetable import CampusTimetableInput
from ..campus_cluster.subskills.minta_campus import ACTION_REGISTRATIONS, name_key, redact_classroom_contact
from ..core import AgentError, Message
from ..reliability.checks import review_findings
from ..reliability.models import Evidence, ReviewContext, Rule


ACTION_INTENT_RULE = Rule(
    "campus.action_plan",
    "核对拟办动作、对象和参数是否符合用户本轮的明确委托或同一事项的补充。"
    "把礼貌地请你帮忙办理的问句理解为委托，结合上下文区分发起办理与询问规则。"
    "候选答案是通过业务校验后真正要展示给用户的确认单参数。核对它与用户原话的意思，不能采用助手举的例子。"
    "目录证据可确认编号、完整名称和简称指向同一对象。业务默认值以服务清单为准。"
    "取消预约按本人的预约记录编号办理。用服务回执中与该编号绑定的资源、场地号和起止时间核对用户的条件。"
    "唯一记录已匹配时，取消确认单只需该记录编号；缺少核对依据或条件不符时仍需澄清。"
    "同一条消息中分开写书名和借期，按一笔借阅审核。「五天」等于 5 天，一周等于 7 天，两周等于 14 天。"
    "如果本轮明确选择了前文场馆时段表中的一项，允许用随附的服务记录补齐该行的场馆、日期及起止时间。"
    "教室预约的时段以及体育馆预约的日期、场地号和时间可按北京时间规范化。核对与用户所选一致。"
    "体育馆预约使用当前登录账号。用户顺带提供老师姓名或电话时，只在其明确要求代办或将其作为预约条件时考虑这些信息。"
    "正在补填或修改同一份办理草稿时，保留已明确的对象和字段，采用本轮的新值。"
    "直接回答上一条缺项提示也是接续同一事项。切换话题后，只有明确接续该事项才能继续。"
    "例如刚展示图书借阅确认单，用户说「改成两天吧」，需保留确认单里的图书并更新借期。"
    "已记录的草稿提供可沿用的对象和字段。依据目录证据把服务编号与用户看到的名称对应起来。"
    "历史中的委托或确认不能代替本轮的意思。"
    "用户委托多笔写操作且尚未选定本笔时，不通过。只读咨询可以和一笔办理同时提出，只审核候选里的那笔办理。"
    "用户只是咨询、转述、否认或说算了，或计划忽略了不支持的附加条件时，不通过。"
    "在 rule_checks 中说明本轮委托和参数是否吻合。",
)
ACTION_CONFIRMATION_RULE = Rule(
    "campus.action_confirmation",
    "只判断本轮用户是否明确同意按 pending 中已展示的对象和条件提交。"
    "pending.previous_reply_is_preview 为真表示上一条回复就是这笔待办的确认提示。"
    "简短肯定只有在直接回应确认提示时才足以同意。中间切过话题时，用户必须明确接续这笔待办。"
    "问句、闲聊、同意另一件事、否定、修改对象或附加条件都不能通过。此前的授权或确认也不能代替本轮。"
    "在 rule_checks 中说明本轮是否同意提交已展示的事项。",
)
CAMPUS_INTENT_TIMEOUT = 20.0


class ActionReview(Enum):
    APPROVED = "approved"
    REJECTED = "rejected"
    UNAVAILABLE = "unavailable"


def campus_action_turns(history):
    """Yield the recorded campus workflow turns, newest first, skipping ordinary chat."""
    for item in reversed(history):
        if item["role"] == "user" and (
            item.get("campus_action_turn") or item.get("classroom_pending")
            or item.get("campus_action_draft") is not None or item.get("pending_campus_action") is not None
        ):
            yield item


def pending_campus_action(history) -> CampusActionPlan | None:
    latest = next(campus_action_turns(history), None)
    if latest is None or latest.get("pending_campus_action") is None:
        return None
    try:
        return CampusActionPlan.model_validate(latest["pending_campus_action"])
    except ValueError:
        return None


def last_answered_user(history):
    if len(history) >= 2 and history[-2]["role"] == "user" and history[-1]["role"] == "assistant":
        return history[-2]
    return None


def campus_action_draft_turn(history):
    turn = next(campus_action_turns(history), None)
    if turn is None:
        return None
    value = turn.get("campus_action_draft") or turn.get("pending_campus_action")
    if isinstance(value, dict) and (value.get("action") in ACTION_REGISTRATIONS or turn is last_answered_user(history)):
        return turn
    return None


def campus_action_draft(history) -> CampusActionPlan | None:
    turn = campus_action_draft_turn(history)
    if turn is None:
        return None
    try:
        return CampusActionPlan.model_validate(turn.get("campus_action_draft") or turn["pending_campus_action"])
    except ValueError:
        return None


def model_dialog_history(history) -> tuple[Message, ...]:
    return tuple(Message(item["role"], redact_classroom_contact(item["content"], pending=True))
                 for item in history if item["role"] in {"user", "assistant"})


def _model_plan(plan: CampusActionPlan) -> dict:
    proposal = plan.model_dump()
    if plan.action == "classroom.start" and "phone" in proposal["arguments"]:
        proposal["arguments"]["phone"] = "[电话已隐藏]"
    return proposal


def pending_confirmation_context(history, plan: CampusActionPlan | None) -> dict | None:
    if plan is None:
        return None
    turn = next(campus_action_turns(history), None)
    if turn is None:
        return None
    preview = turn.get("campus_action_reply")
    direct_reply = last_answered_user(history) is turn and (preview is None or history[-1]["content"] == preview)
    return {
        "plan": _model_plan(plan),
        "preview": redact_classroom_contact(preview, pending=True) if preview else None,
        "previous_reply_is_preview": direct_reply,
    }


def draft_target_is_grounded(context, plan, draft) -> bool:
    if not draft.target:
        return True
    names = {name for value in (plan.target, draft.target) if (name := name_key(value))}
    previous = campus_action_draft(context.history)
    if previous is not None and previous.action == draft.action and name_key(previous.target) in names:
        return True
    if draft.action == "gym.start" and matching_gym_slots(plan, recent_gym_slots(context.history)):
        return True
    messages = [context.query, *(item["content"] for item in context.history if item["role"] == "user")]
    return any(name in name_key(message) for message in messages for name in names)


def _last_timetable_message(history):
    for item in reversed(history):
        if item["role"] != "assistant":
            continue
        if item.get("displayed_timetables") or item.get("gym_timetables") or item.get("specialist_timetables"):
            return item
        if item.get("reply_status") != Status.NEEDS_INPUT.value:
            break
    return {}


def _specialist_tables(item):
    for record in item.get("specialist_timetables") or ():
        try:
            table = json.loads(record["receipt"])
            args = json.loads(record["arguments"]) if isinstance(record.get("arguments"), str) else record.get("arguments")
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            continue
        if isinstance(table, dict) and table.get("verified") is True and isinstance(table.get("rows"), list):
            yield {**table, "query": args}


def _table_query(table):
    args = table.get("query")
    values = {k: table[k] for k in ("service", "date", "end_date", "start_time", "end_time", "page")
              if table.get(k) is not None}
    if isinstance(args, dict):
        values.update((k, v) for k, v in args.items() if v is not None)
    try:
        return CampusTimetableInput.model_validate(values)
    except ValueError:
        return None


def recent_read_context(history):
    """Keep typed filters for any live service, plus the roles that answered the last turn."""
    item = _last_timetable_message(history)
    lookups = []
    shown = []
    displayed = item.get("displayed_timetables") or ()
    for number, table in enumerate([*displayed, *_specialist_tables(item)]):
        parsed = _table_query(table)
        if parsed is None:
            continue
        filters = parsed.model_dump(exclude_defaults=True)
        if filters not in lookups:
            lookups.append(filters)
        if number < len(displayed):
            choices = [{k: row[k] for k in ("id", "resource_id", "title", "name", "court_id", "location", "starts_at", "ends_at")
                        if isinstance(row.get(k), (str, int))}
                       for row in (table.get("rows") or ())[:12] if isinstance(row, dict)]
            if choices:
                shown.append({"lookup": lookups.index(filters) + 1, "rows": choices})
    roles = next((msg.get("campus_roles") or [] for msg in reversed(history) if msg["role"] == "assistant"), [])
    return {"lookups": lookups[:12], "displayed": [t for t in shown if t["lookup"] <= 12], "roles": roles}


def recent_displayed_tables(history, service, *, include_specialist=False):
    item = _last_timetable_message(history)
    tables = [table for table in item.get("displayed_timetables") or ()
              if table.get("service") == service and isinstance(table.get("rows"), list)]
    if tables:
        return tables
    if service == "gym" and item.get("gym_timetables"):
        return [{"rows": rows} for rows in item["gym_timetables"]]
    if include_specialist:
        # A single result named in the reply can support a referential question. Tool row order is private.
        return [table for table in _specialist_tables(item) if table.get("service") == service and
                len(table["rows"]) == 1 and isinstance(table["rows"][0], dict) and
                table["rows"][0].get("name") and table["rows"][0]["name"] in item["content"]]
    return ()


_LIST_POSITION = re.compile(
    r"第\s*([0-9]{1,4}|[一二两三四五六七八九十]{1,3})\s*(?:本|项|个|条|场|块)(?!小时|星期|学期|月|人|问题|条件|要求)"
)
_DIGITS = {word: index for index, word in enumerate("零一二三四五六七八九")} | {"两": 2}


def listed_position(text, pattern=_LIST_POSITION):
    positions = pattern.findall(text)
    if len(positions) != 1:
        return None
    raw = positions[0]
    leading, tens, trailing = raw.partition("十")
    if raw.isdecimal():
        return int(raw)
    if tens and (not leading or leading in _DIGITS) and (not trailing or trailing in _DIGITS):
        return 10 * _DIGITS.get(leading, 1) + _DIGITS.get(trailing, 0)
    return _DIGITS.get(raw)


_COURT_NUMBER = re.compile(r"[1-9][0-9]{0,2}|[一二两三四五六七八九十]{1,3}")
_COURT_UNIT = r"(?:场地|场|桌|训练区|练习区|活动室|教室|球台|台|位)"
_COURT_ITEM = rf"(?:{_COURT_NUMBER.pattern})\s*(?:号\s*(?:{_COURT_UNIT})?)?"
_COURT_LIST = re.compile(rf"{_COURT_ITEM}(?:\s*[、,和及与]\s*{_COURT_ITEM})*")


def gym_court_reply(query, slots, draft=None, *, asked_court=False):
    """Match a literal selection against this conversation's known venues."""
    names = {s["venue_name"]: s["venue_id"] for s in slots}
    if draft and draft.target:
        names.setdefault(draft.target, draft.target)
    if not names:
        return None
    text = unicodedata.normalize("NFKC", query).strip().rstrip("。!").strip()
    text = re.sub(r"^(?:我选|那就选|就选|选)\s*", "", text)
    named = next((name for name in sorted(names, key=len, reverse=True) if text.startswith(name)), None)
    if named:
        text = text[len(named):].lstrip(" 的")
    if not _COURT_LIST.fullmatch(text):
        return None
    target = names[named] if named else draft.target if draft else None
    if not target and len(set(names.values())) == 1:
        target = next(iter(names.values()))
    if not target:
        return None
    if not named and not re.search(_COURT_UNIT, text) and not (
        draft and (asked_court or "start_time" in draft.arguments or "date" in draft.arguments or "、" in text)
    ):
        return None
    numbers = [listed_position(raw, _COURT_NUMBER) for raw in _COURT_NUMBER.findall(text)]
    if not numbers or not all(numbers):
        return None
    courts = list(dict.fromkeys(str(n) for n in numbers))
    if len(courts) > 32:
        return None
    matches = [s for s in slots if target in (s["venue_id"], s["venue_name"]) and s["court_id"] in courts]
    if draft is None and set(courts) != {s["court_id"] for s in matches}:
        return None
    return target, courts, sorted({s["date"] for s in matches})


def resolve_listed_action(query, history, plan):
    """Bind an explicit position to the displayed page before preparing a confirmation."""
    service = {"library.start": "library_catalog", "club.start": "activity", "gym.start": "gym"}.get(plan.action)
    if not service:
        return plan, None
    text = re.sub(r"《[^》]*》|「[^」]*」|“[^”]*”", "", unicodedata.normalize("NFKC", query))
    position = listed_position(text)
    if position is None:
        return plan, None
    tables = recent_displayed_tables(history, service)
    if len(tables) != 1:
        return plan, None
    rows = tables[0]["rows"]
    book = service == "library_catalog"
    id_key, label_key = ("id", "title") if book else ("resource_id", "name")
    label, unit = {"library_catalog": ("书单", "本"), "activity": ("活动表", "项"), "gym": ("场地时段表", "项")}[service]
    if not rows:
        return plan, f"刚才的{label}里没有匹配结果。你想换个名称或查询范围吗？"
    if any(not isinstance(row, dict) or not row.get(id_key) or not row.get(label_key) for row in rows):
        return plan, None
    if not 1 <= position <= len(rows):
        if len(rows) == 1 and service != "gym":
            name = rows[0][label_key]
            return plan, (f"刚才这页只列了《{name}》一本书。你想借这本，还是再看看别的书？" if book else
                          f"刚才这页只有一项活动「{name}」。你想报名这项，还是再看看其他活动？")
        return plan, f"刚才这页{label}共有 {len(rows)} {unit}。你可以告诉我名称，或选第 1 至第 {len(rows)} {unit}。"
    chosen = rows[position - 1]
    named_titles = re.findall(r"《([^》]+)》", query) if book else ()
    if (any(title != chosen[label_key] for title in named_titles)
            or any(row[id_key] != chosen[id_key] and row[label_key] in query for row in rows)):
        return plan, f"刚才这页的第 {position} {unit}是「{chosen[label_key]}」。请确认你想选的名称。"
    if service == "gym":
        if chosen.get("status") != "available":
            return plan, f"表中的第 {position} 项当前无法预约，你想选哪个可用时段？"
        slot = _gym_slot(chosen)
        fields = {key: slot[key] for key in ("date", "court_id", "start_time", "end_time")}
        if any(key in fields and fields[key] != value for key, value in plan.arguments.items()):
            selection = f"{slot['venue_name']}的{slot['court_name']}，{slot['date']} {slot['start_time']}–{slot['end_time']}"
            return plan, f"表中第 {position} 项是{selection}。你想约这个时段吗？"
        return plan.model_copy(update={"target": slot["venue_id"], "arguments": {**plan.arguments, **fields}}), None
    return plan.model_copy(update={"target": chosen[id_key]}), None


def _gym_slot(row):
    start, end = (campus_datetime(row[key]).astimezone(CAMPUS_TIME_ZONE) for key in ("starts_at", "ends_at"))
    return {
        "venue_id": row["resource_id"], "venue_name": row["name"], "court_id": str(row["court_id"]),
        "court_name": row["location"], "date": start.date().isoformat(), "start_time": f"{start:%H:%M}",
        "end_time": "24:00" if start.date() < end.date() and end.hour == end.minute == 0 else f"{end:%H:%M}",
    }


def _recent_gym_tables(history):
    # A specialist can present a selection of its tool results as prose. These named slots
    # can ground a follow-up, but their raw tool order is not a user-visible row number.
    message = _last_timetable_message(history)
    for table in recent_displayed_tables(history, "gym"):
        yield table, None
    for table in _specialist_tables(message):
        if table.get("service") == "gym":
            yield table, message["content"]


def recent_gym_slots(history) -> tuple[dict[str, str], ...]:
    """Read the last displayed timetable, also allowing a follow-up to a clarification."""
    slots = {}
    for table, answer in _recent_gym_tables(history):
        for row in table["rows"] or ():
            if not isinstance(row, dict) or row.get("kind") != "gym" or not isinstance(row.get("name"), str):
                continue
            if answer is not None and row["name"] not in answer:
                continue
            try:
                slot = _gym_slot(row)
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            slots[tuple(slot[key] for key in ("venue_id", "date", "court_id", "start_time", "end_time"))] = slot
    return tuple(slots.values())


def selected_court_lookup(history, target, courts, days):
    """Reuse the conditions of the query that actually returned these named courts."""
    queries = []
    for table, _ in _recent_gym_tables(history):
        if not any(isinstance(row, dict) and target in (row.get("resource_id"), row.get("name"))
                   and str(row.get("court_id")) in courts for row in table["rows"] or ()):
            continue
        previous = _table_query(table)
        fields = previous.model_dump(exclude_defaults=True) if previous else {"service": "gym"}
        if not fields.get("date"):
            if len(days) != 1:
                return None
            fields["date"] = days[0]
        refined = CampusTimetableInput.continue_lookup([fields], {"changes": {"target": target, "court_ids": courts}})
        if refined not in queries:
            queries.append(refined)
    return queries[0] if len(queries) == 1 else None


def matching_gym_slots(plan: CampusActionPlan, slots: tuple[dict[str, str], ...]) -> tuple[dict[str, str], ...]:
    if not plan.arguments.keys() & {"court_id", "start_time", "end_time"}:
        return ()
    target = name_key(plan.target).replace(" ", "")
    return tuple(slot for slot in slots if all(slot.get(key) == value for key, value in plan.arguments.items()) and
                 (not target or target == name_key(slot["venue_id"]) or
                  target == name_key(slot["court_name"]).replace(" ", "") or
                  target in name_key(slot["venue_name"]).replace(" ", "")))


async def review_campus_action(reviewer, context, plan: CampusActionPlan, *, confirmation=None, prepared=None,
                               references=(), gym_slot=None) -> ActionReview:
    classroom = plan.action == "classroom.start"
    if confirmation is None:
        rule, proposal = ACTION_INTENT_RULE, _model_plan(prepared or plan)
    else:
        rule, proposal = ACTION_CONFIRMATION_RULE, {"decision": "confirm", "pending": confirmation}
    instruction = "请根据会话和最后一条用户消息，按所给规则审核这次校园办理意图。"
    if action := ACTION_REGISTRATIONS.get(plan.action):
        instruction += f"服务端登记的动作 {action.id} 的含义是「{action.label}」。"
    if confirmation is None:
        instruction += "这一步只准备确认单。请核对本轮委托或补填的信息与确认单是否一致，实际提交由用户另行确认。"
    if confirmation is None and plan.action in {"gym.start", "gym.close", "classroom.start", "classroom.close"}:
        instruction += f"今天是北京时间 {datetime.now(CAMPUS_TIME_ZONE):%Y-%m-%d}，按此日期理解本轮的相对时间。"
    evidence = []
    if gym_slot is not None:
        evidence.append(Evidence("gym-slot", json.dumps(gym_slot, ensure_ascii=False), "前文已展示的场馆时段表",
                                 status="success"))
    if prepared is not None and prepared != plan:
        evidence.append(Evidence("campus-intent-parameters", json.dumps(_model_plan(plan), ensure_ascii=False),
                                 "同一办理事项从对话中提取的参数", status="success"))
    if confirmation is None and (previous := campus_action_draft(context.history)) is not None and previous.action == plan.action:
        turn = campus_action_draft_turn(context.history)
        draft = {"plan": _model_plan(previous), "direct_reply": turn is last_answered_user(context.history),
                 "awaiting_confirmation": turn.get("pending_campus_action") is not None}
        evidence.append(Evidence("campus-booking-draft", json.dumps(draft, ensure_ascii=False),
                                 "本会话上一次记录的办理草稿", status="success"))
    evidence.extend(references)
    check = ReviewContext(
        messages=(Message("system", instruction),
                  *model_dialog_history(context.history),
                  Message("user", redact_classroom_contact(context.query, pending=classroom))),
        rules=(rule,), evidence=tuple(evidence),
        answer=json.dumps(proposal, ensure_ascii=False), purpose="action_intent",
    )
    try:
        async with asyncio.timeout(CAMPUS_INTENT_TIMEOUT):
            findings = review_findings(check, await reviewer.review(check))
            return ActionReview.REJECTED if findings else ActionReview.APPROVED
    except (AgentError, TimeoutError, ValueError, RecursionError):
        return ActionReview.UNAVAILABLE
