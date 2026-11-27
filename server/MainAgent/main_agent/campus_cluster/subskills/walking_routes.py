"""Walk the campus road graph and return turns without joining unmapped roads."""

import heapq
import json
import os
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from math import asin, atan2, cos, degrees, radians, sin, sqrt


_DIRECTIONS = ("北", "东北", "东", "东南", "南", "西南", "西", "西北")
_GATES = {"门", "校门", "大门", "校区门口", "学校门口", "门口"}
_LOCATION = r"[^，,。！？?!；;、\n]{1,80}?"
_WALK = re.compile(
    rf"(?:请问[，, ]*)?(?:从)?(?P<start>{_LOCATION})(?:步行到|走到|到|去)(?P<destination>{_LOCATION})"
    r"(?:应该|该|要)?(?:怎么走|怎样走|如何走|怎么步行|的步行路线|步行多远|有多远)[呢吗呀啊]?"
)
_CHOICE = re.compile(r"(?:我)?(?:从|在|去|到|选)?([^，,。！？?!；;、\n]{1,35}?)(?:出发|进校|进去|进)?(?:吧|呢)?")
_ROOM = re.compile(r"(?:[0-9]{1,2}(?:楼|层))?([a-z]?[0-9]{2,4}[a-z]?)(?:号)?(?:教室|房间|室)?")
_OSM = "https://www.openstreetmap.org/copyright"


@dataclass(frozen=True)
class Segment:
    name: str
    path: tuple
    distance: float
    source: str


def distance_m(start, end):
    lng1, lat1 = map(radians, start)
    lng2, lat2 = map(radians, end)
    a = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lng2 - lng1) / 2) ** 2
    return 12_742_000 * asin(sqrt(min(1.0, a)))


def _path(points):
    path = tuple(tuple(point) for point in points)
    if len(path) < 2 or any(len(point) != 2 or not (-180 <= point[0] <= 180 and -90 <= point[1] <= 90) for point in path):
        raise ValueError("无效的路线坐标")
    return path


def _load(root, campus_id):
    with (root / "base_map.geojson").open(encoding="utf-8") as stream:
        base = json.load(stream)
    with (root / "walking_routes.json").open(encoding="utf-8") as stream:
        config = json.load(stream)
    if config["campus_id"] != campus_id or base["metadata"]["campus_id"] != campus_id:
        raise ValueError("路网与当前校区不一致")
    graph, nodes = defaultdict(list), {}
    overrides, replaced = config["road_names"], set(config.get("replaced_edges", ()))

    def add(start, end, path, name, source):
        if nodes.setdefault(start, path[0]) != path[0] or nodes.setdefault(end, path[-1]) != path[-1]:
            raise ValueError("同一路网节点的位置不一致")
        length = sum(distance_m(a, b) for a, b in zip(path, path[1:]))
        if length > 0:
            graph[start].append((end, Segment(name, path, length, source)))
            graph[end].append((start, Segment(name, path[::-1], length, source)))

    for feature in base["features"]:
        data = feature["properties"]
        if data["kind"] != "walkway_candidate" or feature["id"] in replaced:
            continue
        tags = data.get("tags", {})
        if tags.get("foot") in {"no", "private"} or (
            tags.get("access") in {"no", "private"} and tags.get("foot") not in {"yes", "designated", "permissive"}
        ):
            continue
        add(data["from_node"], data["to_node"], _path(feature["geometry"]["coordinates"]),
            overrides.get(feature["id"]) or data.get("name") or "校内道路", _OSM)
    for item in config["connections"]:
        add(item["from_node"], item["to_node"], _path(item["path"]), item["name"], item["source"])
    places = config["places"]
    if any(place["node"] not in nodes for place in places):
        raise ValueError("有地点未接入步行路网")
    return graph, nodes, places


def _place_names(place):
    return (place["id"], place["name"], *place.get("aliases", ()))


def walking_places(root, campus_id):
    try:
        _, nodes, places = _load(root, campus_id)
        return [{"id": place["id"], "name": place["name"], "coordinates": nodes[place["node"]]} for place in places]
    except (OSError, ValueError, TypeError, KeyError):
        return []


def _place_term(value):
    term = "".join(unicodedata.normalize("NFKC", value).casefold().split())
    for prefix in ("中国传媒大学北京校区", "中传北京校区", "中国传媒大学", "北京校区", "中传"):
        if term.startswith(prefix) and term != prefix:
            return term[len(prefix):].removeprefix("的")
    return term


def _room_number(term, place):
    for name in _place_names(place):
        building = _place_term(name)
        if building.endswith(("楼", "教")) and term.startswith(building):
            if match := _ROOM.fullmatch(term[len(building):]):
                return match[1].upper()
    return None


def _named_places(term, places):
    exact = [place for place in places if term in {_place_term(name) for name in _place_names(place)}]
    return exact or [place for place in places if _room_number(term, place)]


def _matches(value, places):
    term = _place_term(value)
    if not term:
        return []
    if term in _GATES:
        return [place for place in places if place["id"].endswith("-gate")]
    return _named_places(term, places) or [
        place for place in places if any(term in _place_term(name) for name in _place_names(place))
    ]


def walking_place_id(root, value):
    term = _place_term(value)
    try:
        with (root / "walking_routes.json").open(encoding="utf-8") as stream:
            places = json.load(stream)["places"]
        matches = _named_places(term, places)
        return matches[0]["id"] if len(matches) == 1 else None
    except (OSError, KeyError, TypeError, ValueError):
        return None


def known_walking_place(root, value):
    return _place_term(value) in _GATES or walking_place_id(root, value) is not None


def named_walk_request(root, query, history=()):
    """Recognize a single walking question using names in this campus's own map."""
    text = query.strip().rstrip("？?。！!").strip()
    match = _WALK.fullmatch(text)
    choice = None
    if match is None:
        if (len(history) < 2 or history[-1].role != "assistant" or history[-2].role != "user"
                or not (reply := _CHOICE.fullmatch(text))):
            return None
        match = _WALK.fullmatch(history[-2].content.strip().rstrip("？?。！!").strip())
        if match is None:
            return None
        choice = _place_term(reply[1])
    try:
        with (root / "walking_routes.json").open(encoding="utf-8") as stream:
            places = json.load(stream)["places"]
    except (OSError, KeyError, TypeError, ValueError):
        return None
    endpoints = {field: _place_term(value) for field, value in match.groupdict().items()}
    if not all(value in _GATES or len(_named_places(value, places)) == 1 for value in endpoints.values()):
        return None
    if choice is not None:
        # A bare place name can fill one ambiguous endpoint of the immediately preceding question.
        missing = [field for field, value in endpoints.items() if value in _GATES]
        if len(missing) != 1 or not any(choice in {_place_term(name) for name in _place_names(place)}
                                        for place in _matches(endpoints[missing[0]], places)):
            return None
        endpoints[missing[0]] = choice
    return endpoints


def _shortest(graph, start, end):
    costs = {start: 0.0}
    parent = {}
    queue = [(0.0, start)]
    while queue:
        cost, node = heapq.heappop(queue)
        if node == end:
            segments = []
            while node != start:
                node, segment = parent[node]
                segments.append(segment)
            return segments[::-1]
        if cost != costs[node]:
            continue
        for other, segment in graph[node]:
            candidate = cost + segment.distance
            if candidate < costs.get(other, float("inf")):
                costs[other] = candidate
                parent[other] = node, segment
                heapq.heappush(queue, (candidate, other))
    return None


def _direction(start, end):
    dx = (end[0] - start[0]) * cos(radians((start[1] + end[1]) / 2))
    angle = degrees(atan2(dx, end[1] - start[1]))
    return _DIRECTIONS[round(angle / 45) % 8]


def _steps(segments):
    rows = []
    path = [segments[0].path[0]]
    for segment in segments:
        path.extend(segment.path[1:])
        for start, end in zip(segment.path, segment.path[1:]):
            distance = distance_m(start, end)
            if distance < 1:
                continue
            direction = _direction(start, end)
            if rows and rows[-1]["road"] == segment.name and (
                rows[-1]["direction"] == direction or distance < 12
            ):
                rows[-1]["distance_m"] += distance
            else:
                rows.append({"road": segment.name, "direction": direction, "distance_m": distance})
    for row in rows:
        row["distance_m"] = max(1, round(row["distance_m"]))
    return rows, path


def resolve_walk(root, campus_id, start, destination):
    try:
        graph, nodes, places = _load(root, campus_id)
    except (OSError, ValueError, TypeError, KeyError):
        return {"status": "walking_routes_unavailable"}
    endpoints = {}
    for field, value in (("start", start), ("destination", destination)):
        candidates = _matches(value, places)
        if len(candidates) != 1:
            return {"status": "ambiguous" if candidates else "no_match", "field": field,
                    "candidates": [place["name"] for place in candidates[:8]]}
        endpoints[field] = candidates[0]
    source, target = endpoints["start"]["node"], endpoints["destination"]["node"]
    points = {field: {"name": place["name"], "coordinates": nodes[place["node"]], "note": place.get("note")}
              for field, place in endpoints.items()}
    if room := _room_number(_place_term(destination), endpoints["destination"]):
        points["destination"]["room"] = room
    if source == target:
        return {"status": "same_place", **points}
    segments = _shortest(graph, source, target)
    if segments is None:
        return {"status": "no_connected_route", **points}
    steps, path = _steps(segments)
    map_url = os.getenv("CAMPUS_MAP_SOURCE_URL", "").strip()
    return {"status": "walking_route", **points, "distance_m": round(sum(segment.distance for segment in segments)),
            "steps": steps, "path": path, "sources": list(dict.fromkeys(filter(None, (_OSM, map_url, *(part.source for part in segments))))),
            "access": "按校内现行通行标识和开放情况行走。"}


def walk_reply(receipt):
    """Render only the current map result when a choice is needed or reviewed prose is unavailable."""
    requested = receipt["requested"]
    status, field = receipt.get("status"), receipt.get("field")
    if field in ("start", "destination") and status == "ambiguous":
        candidates = receipt.get("candidates")
        if not isinstance(candidates, list) or not candidates or not all(isinstance(c, str) and c for c in candidates):
            return None
        which = "哪个校门" if _place_term(requested[field]) in _GATES else "哪个地点"
        question = (f"你打算从{which}出发去{requested['destination']}？" if field == "start"
                    else f"从{requested['start']}出发，你想去{which}？")
        return (question + "地图上可选" + "、".join(candidates) + "。", "needs_input")
    if field in ("start", "destination") and status == "no_match":
        label = "出发点" if field == "start" else "目的地"
        return (f"地图里没找到{label}「{requested[field]}」。可以告诉我附近的校门或楼名吗？", "needs_input")
    if status == "walking_routes_unavailable":
        return ("校园步行路网暂时无法读取，请稍后重试。", "insufficient_evidence")
    if status not in {"walking_route", "same_place", "no_connected_route"}:
        return None
    start, end = receipt.get("start"), receipt.get("destination")
    if not all(isinstance(point, dict) and isinstance(point.get("name"), str) for point in (start, end)):
        return None
    room = end.get("room")
    indoor = f"到{end['name']}后，请按楼内标识确认 {room} 室。" if isinstance(room, str) and room else ""
    if status == "same_place":
        if indoor:
            return (f"你已到{end['name']}。请按楼内标识确认 {room} 室。", "completed")
        return (f"地图上「{start['name']}」和「{end['name']}」是同一个位置。", "completed")
    if status == "no_connected_route":
        return (f"地图已找到「{start['name']}」和「{end['name']}」，目前没有连通两地的步行路线。", "partial")
    steps = receipt.get("steps")
    if not (isinstance(receipt.get("distance_m"), int) and isinstance(steps, list) and steps
            and all(isinstance(step, dict) and isinstance(step.get("road"), str)
                    and step.get("direction") in _DIRECTIONS and isinstance(step.get("distance_m"), int) for step in steps)):
        return None
    lines = [f"从{start['name']}到{end['name']}，步行约 {receipt['distance_m']} 米。", ""]
    lines.extend(f"{i}. 沿{step['road']}向{step['direction']}走约 {step['distance_m']} 米。" for i, step in enumerate(steps, 1))
    lines.extend(note for note in (start.get("note"), end.get("note"), indoor, receipt.get("access")) if isinstance(note, str) and note)
    sources = [f"[{title}]({url})" for title, url in (("校园地图", os.getenv("CAMPUS_MAP_SOURCE_URL", "").strip()), ("OpenStreetMap", _OSM))
               if url in receipt.get("sources", ())]
    if sources:
        lines.append(" · ".join(sources))
    return ("\n".join(lines), "completed")
