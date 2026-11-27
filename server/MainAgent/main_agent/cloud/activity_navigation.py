"""Connect a conversational walking request to a currently visible activity."""

import asyncio
import json
import re
import unicodedata

from ..campus_cluster.subskills.campus_timetable import CampusTimetableInput
from ..campus_cluster.subskills.campus_street_view import campus_place_id, is_walking_place
from ..campus_cluster.subskills.walking_routes import walk_reply
from .campus_planning import listed_position, recent_displayed_tables


WALK = re.compile(
    r"(?:怎么|怎样|如何)(?:走|到达|到|过去|前往|去(?!报名|办理|预约|借|查|了解))|怎么才能到|步行路线|导航|带路"
)
EVENT = re.compile(r"活动(?!中心|室|楼)|交流|讲座|工作坊|实训|训练|见面会|展映|导览|论坛|比赛|演出|参加")
ORIGIN = re.compile(r"(?:我(?:现在|目前)?在|从)\s*([^，,。？?！!\s]{1,50}?)(?=出发|步行|走到|前往|怎么|怎样|如何|到|去|[，,。？?！!\s]|$)")
REFERENCE = re.compile(r"这个|那个|这场|那场|那里|这里|刚才|上面|这项|集合|活动现场")
ORIGIN_REPLY = re.compile(r"(?P<prefix>我(?:现在|目前|就)?在|从)?(?P<place>[\w· -]{1,35}?)(?:出发|这边)?(?:吧|呢)?")
ASK_ORIGIN = re.compile(r"(?:从|由)(?:哪儿|哪里|哪边|哪个[^，,。?!]{0,12})出发|(?:出发点|起点)(?:是|在)(?:哪儿|哪里|哪边)")
LEGACY_DESTINATION = re.compile(
    r"(?:^|[，,。?!\n]|出发)\s*(?:(?:你(?:要|想|准备))?(?:去|到|前往)|"
    r"(?:目的地|(?:活动|集合|举办)地点)(?:是|在|为)|(?:这[个项场]|该)活动在|[「《][^」》\n]+[」》]在)"
    r"\s*[「《“【]?(?P<place>[^，,。?!」》”】\n；;：:]{1,80})"
)
LEGACY_PLACE_END = re.compile(r"\s*(?:这件事|的话|之前|怎么走|的路线|还需要|只差)")


def _text(value):
    return unicodedata.normalize("NFKC", value).strip(" 。，,！？!?")


def _previous(history):
    return next((item for item in reversed(history) if item["role"] == "assistant"), {})


def _origin(text):
    found = ORIGIN.search(text)
    return re.sub(r"(?:这边|呢|吧)$", "", found[1]) if found else ""


def legacy_activity_walk(query, history):
    """Recover the destination when an older reply asked for a starting point in prose."""
    current = ORIGIN_REPLY.fullmatch(_text(query))
    if not current:
        return None
    # A failed origin reply can be repeated. Read at most one extra turn and stop at a new topic.
    end = len(history)
    if end >= 2 and history[-2]["role"] == "user" and history[-1]["role"] == "assistant" and (
        history[-1].get("reply_status") in {None, "insufficient_evidence", "failed"}
        and (previous := ORIGIN_REPLY.fullmatch(_text(history[-2]["content"])))
        and is_walking_place(previous["place"])
    ):
        end -= 2
    if end < 2:
        return None
    question, answer = history[end - 2:end]
    if question["role"] != "user" or answer["role"] != "assistant" or answer.get("activity_navigation"):
        return None
    if not WALK.search(question["content"]):
        return None
    question_text = _text(answer["content"])
    prompt = ASK_ORIGIN.search(question_text)
    if not prompt or not is_walking_place(current["place"]):
        return None
    # Ignore subsequent examples of possible starting points.
    end_of_question = question_text.find("?", prompt.end())
    lead = question_text[:end_of_question] if end_of_question >= 0 else question_text
    candidates = {LEGACY_PLACE_END.split(match["place"], maxsplit=1)[0].strip() for match in LEGACY_DESTINATION.finditer(lead)}
    destinations = [candidate for candidate in candidates if campus_place_id(candidate)]
    if len(destinations) == 1:
        return {"start": current["place"], "destination": destinations[0]}, history[:end - 2]
    return None


def _choices(rows):
    return [{"id": row["resource_id"], "name": row["name"], "location": row.get("location"), "place_id": row.get("place_id")} for row in rows
            if row.get("kind", "activity") == "activity" and row.get("resource_id") and row.get("name")]


def _selection(choices, text):
    position = int(text) if re.fullmatch(r"[0-9]{1,3}", text) else listed_position(text)
    if position and position <= len(choices):
        return choices[position - 1]["id"]
    named = [row for row in choices if row["name"] in text or text == row["id"]]
    return named[0]["id"] if len(named) == 1 else ""


def activity_walk_turn(query, history, named_walk=None):
    """Handle explicit activity directions and replies to the last map question; the router handles other intents."""
    text = _text(query)
    previous = _previous(history).get("activity_navigation") or {}
    walk = WALK.search(text)
    if not walk and not previous and not named_walk:
        return None
    choices = previous.get("choices", [])
    service = previous.get("service", "activity")
    if not choices:
        for scope in ("activity", "my_activities"):
            tables = recent_displayed_tables(history, scope, include_specialist=True)
            if tables:
                choices = _choices(tables[-1]["rows"])
                service = scope
                break
    if named_walk:
        if not choices:
            return None
        destination = campus_place_id(named_walk["destination"])
        related = [r for r in choices if destination and (r.get("place_id") or campus_place_id(r.get("location") or "")) == destination]
        if len(related) == 1:
            return CampusTimetableInput(service=service, target=related[0]["id"], walk_from=named_walk["start"])
        return None
    start = _origin(text)
    selected = _selection(choices, text)
    if not walk:
        selection = re.sub(r"^(?:我选|就选|选|我想去|我要去)|(?:吧|那场)$", "", text)
        if previous.get("stage") == "activity" and selected and (
            selection in {r["name"] for r in choices} or re.fullmatch(r"(?:第)?[0-9一二两三四五六七八九十]+[项个场条]?", selection)
        ):
            return CampusTimetableInput(service=service, target=selected, walk_from=start or previous.get("origin", ""))
        if len(choices) != 1 or not previous:
            return None
        # A bare landmark can answer the immediately preceding origin question.
        bare = ORIGIN_REPLY.fullmatch(text)
        if not bare or (previous.get("stage") != "origin" and not bare["prefix"]):
            return None
        candidate = bare["place"].strip()
        if not is_walking_place(candidate):
            return None
        return CampusTimetableInput(service=service, target=choices[0]["id"], walk_from=candidate)
    if re.search(r"帮我报名|我要报名|顺便|另外|几点|什么时候|介绍一下|今天|明天|后天|下周|本周|星期|周[一二三四五六日天]|\d月\d", text):
        return None  # Let the router plan the other requested tasks as well.
    remainder = WALK.sub("", ORIGIN.sub("", text))
    refers_back = REFERENCE.search(text) or re.fullmatch(r"(?:那|我|请问|出发|过去|去|呢|啊|呀|[,\s])*", remainder)
    if selected or (choices and refers_back):
        if not selected and len(choices) == 1:
            selected = choices[0]["id"]
        if selected:
            return CampusTimetableInput(service=service, target=selected, walk_from=start)
        # Carry forward the previous filters so the choice is drawn from the same list.
        tables = recent_displayed_tables(history, service)
        prior = dict(tables[-1].get("query") or {}) if tables else {}
        return CampusTimetableInput.model_validate({**prior, "service": service, "walk_from": start, **(
            {} if prior else {"all_dates": True})})
    if not EVENT.search(text) or (not choices and REFERENCE.search(text) and history):
        return None
    if "我报名的" in text or "我参加的" in text:
        service = "my_activities"
    else:
        service = "activity"
    phrase = ORIGIN.sub("", text)
    phrase = WALK.sub("", phrase)
    phrase = re.sub(r"^(?:(?:请问|请帮我|请|我想知道|我想|我要|我报名的|我参加的|步行|出发|去|到|往|参加|前往|一下)|[\s,，])+",
                    "", phrase)
    phrase = re.sub(r"(?:的?(?:活动现场|活动地点|集合地点|举办地点|集合点|现场)|的路线|应该|该|要|呢|吗|呀|啊|[\s,，])+$", "", phrase)
    phrase = phrase.strip(" 《》「」“”")
    if phrase in {"活动", "这个活动", "那个活动", "校园活动", "这场活动"}:
        phrase = ""
    if len(phrase) > 120:
        return None
    return CampusTimetableInput(service=service, target=phrase, all_dates=True, walk_from=start)


def grounded_origin(query, history, proposed):
    if explicit := _origin(_text(query)):
        return explicit
    if proposed and proposed in query:
        return proposed
    previous = _previous(history).get("activity_navigation") or {}
    if previous.get("stage") == "activity" and proposed and proposed == previous.get("origin"):
        return previous["origin"]
    if len(history) >= 2 and history[-2]["role"] == "user":
        last = _text(history[-2]["content"])
        if re.fullmatch(r"我(?:现在|目前)?在[\w· -]{1,35}", last) and not WALK.search(last):
            return _origin(last)
    return ""


def route_selection(table, origin):
    rows = table["rows"]
    choices = _choices(rows)
    state = {"choices": choices, "origin": origin, "service": table["service"]}
    if not choices:
        return None, "当前可见的活动列表里没有找到这场活动。能告诉我活动列表里的名称吗？", {**state, "stage": "activity"}
    if len(choices) != 1 or table.get("total", len(choices)) > 1:
        options = "\n".join(f"{i}. {r['name']}（{r['starts_at'][:16].replace('T', ' ')}，{r['location']}）"
                            for i, r in enumerate(rows, 1))
        return None, f"你想去的是哪一场？可以回复活动名或序号。\n\n{options}", {**state, "stage": "activity"}
    row = rows[0]
    state["stage"] = "origin"
    if not origin:
        return None, f"「{row['name']}」在{row['location']}。你从哪里出发？可以告诉我附近的校门或楼名。", state
    return row, None, state


async def campus_route_reply(agent, conversation_id, origin, destination, *, activity=None):
    if activity and not campus_place_id(destination):
        destination = activity["location"]
        if not campus_place_id(destination):
            return f"「{activity['name']}」登记的地点是{destination}，校园步行地图暂时无法定位。", "insufficient_evidence", None
    try:
        async with asyncio.timeout(30):
            reply = await agent.walk_route(str(conversation_id), origin, destination)
        if reply.status != "success":
            return reply.content, "insufficient_evidence", None
        route = json.loads(reply.content)
        requested = {"start": origin, "destination": activity["location"] if activity else destination}
        content, status = walk_reply({**route, "requested": requested}) or (
            "暂时无法读取校园步行路线，请稍后再试。", "insufficient_evidence",
        )
        if activity:
            content = f"「{activity['name']}」的地点是{activity['location']}。\n\n{content}"
        path = [route["start"]["coordinates"]] if route["status"] == "same_place" else route.get("path")
        if route["status"] not in {"walking_route", "same_place"} or not path:
            return content, status, None
        card = {"start": route["start"]["name"], "destination": route["destination"]["name"],
                "distance_m": route.get("distance_m", 0), "path": path, "campus_id": route["campus_id"]}
        if activity:
            card["activity"] = activity["name"]
        return content, status, card
    except (TimeoutError, ValueError, KeyError, TypeError):
        return "暂时无法读取校园步行路线，请稍后再试。", "insufficient_evidence", None
