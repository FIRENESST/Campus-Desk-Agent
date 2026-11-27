"""Read the authenticated campus services' current timetable."""

import re
from datetime import date, timedelta
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from ...reliability.models import ToolResult
from ..gym_booking import has_booking_clock, has_booking_time_range
from ..skills import Skill, SkillInput


MAX_TIMETABLE_DAYS = 31
ACTIVITY_SERVICES = frozenset({"activity", "my_activities"})
DATE_PATTERN = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"
CLOCK_PATTERN = r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"
END_CLOCK_PATTERN = r"^(?:(?:[01][0-9]|2[0-3]):[0-5][0-9]|24:00)$"
_WEEK_OFFSET = {"上上周": -2, "上周": -1, "本周": 0, "这周": 0, "下下周": 2, "下周": 1}
_WHOLE_WEEK = re.compile(rf"(?:{'|'.join(_WEEK_OFFSET)})(?!\s*(?:的\s*)?(?:(?:周|星期|礼拜)\s*)?[一二三四五六日天末1-7])")
_WEEKEND = re.compile(rf"({'|'.join(_WEEK_OFFSET)})\s*(?:的\s*)?(?:周)?末")
_STOCK_COUNT = re.compile(r"几[本册]|多少[本册]|可借(?:册数|数量)|(?:还剩|剩余|有)多少")
_PART_OF_WEEK = re.compile(
    r"(?:周|星期|礼拜)\s*[一二三四五六日天末1-7]|工作日|周中|周初|周末|剩[余下]|截至|截止|"
    r"今天|明天|昨天|后天|前天|上半周|下半周|[前后头末最][一二三四五六两\d]+天|"
    r"月\s*[初底末一二三四五六七八九十廿\d]|\d+[号日]|\d{4}-\d{2}-\d{2}"
)
_DAYPARTS = {
    "凌晨": ("00:00", "06:00"), "早上": ("06:00", "12:00"), "上午": ("06:00", "12:00"),
    "下午": ("12:00", "18:00"), "傍晚": ("18:00", "21:00"), "晚上": ("18:00", "24:00"),
}
_DAYPART = re.compile(rf"({'|'.join(_DAYPARTS)})(?!\s*(?:说|问|提到))\s*(之前|以前|之后|以后|过后|前|后)?")
_FLEXIBLE_WINDOW = re.compile(r"之间|之内|以内|至少|最少|最短|空档|空当|(?:空闲|可约|空余|可用)(?:的)?(?:时间段?|时段)|哪(?:些|个|段)时(?:间|段)")


def stated_timetable_window(query: dict, text: str, today: date) -> dict:
    """Ground explicit calendar periods and inventory qualifiers in a typed lookup."""
    if query.get("service") == "library_catalog":
        if (query.get("target") and query.get("available_only") is True
                and not query.get("min_remaining") and _STOCK_COUNT.search(text)):
            return {**query, "available_only": False}
        return query
    target = query.get("target")
    if isinstance(target, str) and len(target) > 1:
        text = text.replace(target, "", 1)
    fields = {}
    if (query.get("service") in {"gym", "classroom"} and query.get("available_only") is True
            and query.get("min_minutes", 1) == 1 and has_booking_time_range(text)
            and (not _FLEXIBLE_WINDOW.search(text) or "全程" in text or "整段" in text)):
        start, end = query.get("start_time"), query.get("end_time")
        if (isinstance(start, str) and re.fullmatch(CLOCK_PATTERN, start)
                and isinstance(end, str) and re.fullmatch(END_CLOCK_PATTERN, end)):
            minutes = 60 * (int(end[:2]) - int(start[:2])) + int(end[3:]) - int(start[3:])
            if minutes > 1:
                fields["min_minutes"] = minutes
    if (query.get("start_time", "00:00"), query.get("end_time", "24:00")) == ("00:00", "24:00"):
        periods = set()
        for part, relation in _DAYPART.findall(text):
            start, end = _DAYPARTS[part]
            if relation.endswith("前"):
                start, end = "00:00", start
            elif relation.endswith("后"):
                start, end = end, "24:00"
            periods.add((start, end))
        if len(periods) == 1 and "全天" not in text and not has_booking_clock(text):
            start, end = periods.pop()
            if start < end:
                fields.update(start_time=start, end_time=end)

    remaining_text = _WEEKEND.sub("", text)
    weekends = {_WEEK_OFFSET[week] for week in _WEEKEND.findall(text)}
    weeks = {_WEEK_OFFSET[week] for week in _WHOLE_WEEK.findall(remaining_text)}
    if len(weekends) == 1 and not weeks and not _PART_OF_WEEK.search(remaining_text):
        saturday = today + timedelta(days=weekends.pop() * 7 + 5 - today.weekday())
        fields.update(date=saturday.isoformat(), end_date=(saturday + timedelta(days=1)).isoformat())
    elif len(weeks) == 1 and not weekends and not _PART_OF_WEEK.search(text):
        start = today + timedelta(days=weeks.pop() * 7 - today.weekday())
        fields.update(date=start.isoformat(), end_date=(start + timedelta(days=6)).isoformat())

    return {**query, **fields, "all_dates": False} if fields else query


class CampusTimetableInput(SkillInput):
    service: Literal["classroom", "gym", "activity", "my_activities", "schedule", "personal", "library_catalog", "library", "my_loans"] = Field(
        description="教室、体育场馆、公开活动、本人已报名活动、本人课程/授课、个人日程、当前馆藏余量、匿名馆藏借期、本人借期",
    )
    date: str | None = Field(default=None, pattern=DATE_PATTERN, description="北京时间起始日期。通常可省略为今天，按名称或简介查活动时可不限制日期")
    end_date: str | None = Field(default=None, pattern=DATE_PATTERN, description="含当日的结束日期，最多查 31 天")
    start_time: str = Field(default="00:00", pattern=CLOCK_PATTERN, description="每天查询的起始钟点，HH:MM")
    end_time: str = Field(default="24:00", pattern=END_CLOCK_PATTERN, description="每天查询的结束钟点，HH:MM")
    target: str = Field(default="", max_length=120, description="名称或编号。查校园活动时也可传活动简介中的关键词")
    walk_from: str | None = Field(default=None, max_length=80, description="用户询问去活动的走法时填写其出发地。尚未提供起点时填空字符串，仅查活动资料时省略")
    booking_type: Literal["gym", "classroom"] | None = Field(default=None, description="在个人日程中只查本人仍有效的场馆或教室预约")
    all_dates: bool = Field(default=False, description="查询全部已登记校园活动且不限制日期时使用")
    available_only: bool = Field(default=False, description="只列空闲时段、仍有名额的活动或有可借副本的书")
    occupied_only: bool = Field(default=False, description="只列已占用的教室/场馆时段或报名名额已满的活动")
    court_id: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,2}$", description="体育场馆内的场地或桌号，单独填写阿拉伯数字，例如 2")
    court_ids: list[Annotated[str, Field(pattern=r"^[1-9][0-9]{0,2}$")]] = Field(
        default_factory=list, max_length=32, description="一次查询同一体育场馆的多个场地号，例如 [\"1\", \"2\"]")
    min_minutes: int = Field(default=1, ge=1, le=1440, description="教室或场馆的连续可用分钟数下限")
    min_capacity: int = Field(default=0, ge=0, le=10000, description="教室容量下限")
    min_remaining: int = Field(default=0, ge=0, le=1_000_000, description="每一场次、活动或每种书至少还剩多少可预约名额或可借册数")
    group_by_course: bool = Field(default=False, description="查课表时按课程名汇总，给出不同课程数和每门课的上课次数")
    page: int = Field(default=1, ge=1, le=10000, description="时段表页码")

    @field_validator("court_id", mode="before")
    @classmethod
    def numeric_court_id(cls, value):
        return str(value) if type(value) is int else value

    @field_validator("court_ids", mode="before")
    @classmethod
    def numeric_court_ids(cls, values):
        if isinstance(values, str):
            values = values.split(",")
        return [str(v) if type(v) is int else v for v in values] if isinstance(values, list) else values

    def matches_court(self, court_id):
        court = str(court_id)
        return (self.court_id is None or court == self.court_id) and (not self.court_ids or court in self.court_ids)

    @classmethod
    def continue_lookup(cls, recent, followup):
        if not isinstance(followup, dict) or followup.keys() - {"index", "changes"}:
            raise ValueError("无效的查询补充")
        index = followup.get("index", 1 if len(recent) == 1 else None)
        changes = followup.get("changes")
        if type(index) is not int or not 1 <= index <= len(recent) or not isinstance(changes, dict):
            raise ValueError("需要选择要继续的查询")
        if "service" in changes or changes.keys() - cls.model_fields.keys():
            raise ValueError("查询条件不适用")
        fields = {**recent[index - 1], "page": 1}
        fields.pop("walk_from", None)
        if "date" in changes:
            fields.pop("end_date", None)
            fields.pop("all_dates", None)
        if changes.get("all_dates"):
            for key in ("date", "end_date", "start_time", "end_time"):
                fields.pop(key, None)
        for left, right in (("court_id", "court_ids"), ("available_only", "occupied_only")):
            if changes.get(left):
                fields.pop(right, None)
            if changes.get(right):
                fields.pop(left, None)
        return cls.model_validate({k: v for k, v in {**fields, **changes}.items() if v is not None})

    @property
    def has_window(self):
        return self.date is not None or (self.start_time, self.end_time) != ("00:00", "24:00")

    @property
    def search_all_activities(self):
        return (self.service in ACTIVITY_SERVICES and not self.has_window
                and bool(self.service == "my_activities" or self.target.strip() or self.all_dates))

    @model_validator(mode="after")
    def validate_window(self):
        if self.walk_from is not None and self.service not in ACTIVITY_SERVICES:
            raise ValueError("只有校园活动可以按活动地点接续步行导航")
        if self.start_time >= self.end_time:
            raise ValueError("时段结束须晚于开始")
        if self.date is None and self.end_date is not None:
            raise ValueError("日期范围需要起始日期")
        if self.date is not None:
            first = date.fromisoformat(self.date)
            last = date.fromisoformat(self.end_date or self.date)
            if not (date.min < first <= last < date.max - timedelta(days=1)
                    and (last - first).days < MAX_TIMETABLE_DAYS):
                raise ValueError("请选择有效的日期范围，最多 31 天")
        if self.service not in {"classroom", "gym", "activity", "my_activities", "library_catalog"} and self.available_only:
            raise ValueError("余量筛选适用于教室、体育场馆、活动和馆藏")
        if self.service not in {"classroom", "gym", "activity", "my_activities"} and self.occupied_only:
            raise ValueError("占满筛选适用于教室、体育场馆和活动")
        if self.service not in {"classroom", "gym"} and self.min_minutes != 1:
            raise ValueError("连续可用时长适用于教室和体育场馆")
        if self.occupied_only and self.available_only:
            raise ValueError("请选择占用或空闲状态中的一种")
        if self.booking_type and self.service != "personal":
            raise ValueError("个人预约筛选只适用于本人日程")
        if self.court_id is not None and self.court_ids:
            raise ValueError("场地号筛选只能指定一种格式")
        if (self.court_id is not None or self.court_ids) and self.service != "gym" and self.booking_type != "gym":
            raise ValueError("场地号筛选适用于体育场馆")
        if self.service != "classroom" and self.min_capacity:
            raise ValueError("容量筛选适用于教室")
        if self.min_remaining and (self.occupied_only or self.service not in {"gym", "activity", "my_activities", "library_catalog"}):
            raise ValueError("最低剩余名额或册数适用于有余量的体育场馆、活动和馆藏")
        if self.group_by_course and self.service != "schedule":
            raise ValueError("按课程名汇总仅适用于本人课表和授课安排")
        if self.all_dates and (self.service not in ACTIVITY_SERVICES or self.has_window):
            raise ValueError("查全部日期仅适用于未指定时段的校园活动")
        return self


async def _unbound(_context, _args):
    return ToolResult("请登录并完成校园身份认证后查询时段。", "error")


CAMPUS_TIMETABLE = Skill(
    "campus_timetable",
    "查询实时校务时段表。教室查询可预约空档、占用时间和容量；体育场馆查询场地号、起止时间和余量；"
    "activity 查询公开校园活动简介、地点、起止时间和名额，my_activities 只查询本人已报名活动。可按名称、简介或名额筛选。"
    "schedule 查询本人课程或授课；personal 查询本人课程、已报名活动、预约和自定义日程；"
    "单独查自己预约的场馆或教室几点开始、地点或场地号时，personal 填 booking_type 为 gym 或 classroom。"
    "library_catalog 按书名、作者或馆藏编号查当前馆藏和可借册数。"
    "library 查询匿名馆藏借期及到期时间；my_loans 查询本人借期。"
    "把今天、明天等相对日期按当前北京时间换算。所有时段以回执中的 starts_at、ends_at 为准。"
    "问哪间教室空闲时可不填 target，设置 available_only，并按需传入钟点、最少分钟数或人数。"
    "有下一页时继续查或说明当前页范围。",
    CampusTimetableInput, _unbound, read_only=True,
)
