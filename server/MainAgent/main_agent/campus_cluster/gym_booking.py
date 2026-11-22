"""Ground field updates to a pending sports venue reservation in the user's reply."""

import re
import unicodedata
from datetime import date, timedelta


_NUMBER = r"[0-9一二两三四五六七八九十]{1,3}"
_COURT_SUFFIX = r"(?:场|桌|位|台|训练区|练习区)"
_RELATIVE_DAYS = {"今天": 0, "今日": 0, "明天": 1, "明日": 1, "后天": 2, "大后天": 3}
_DATE_REPLY = re.compile(rf"(?:那就|就|定在|改到|改成|选)?\s*({'|'.join(_RELATIVE_DAYS)})\s*(?:吧|就行|就好|即可)?")
_DATE = re.compile(
    r"(?P<relative>大后天|后天|明天|明日|今天|今日)"
    r"|(?:星期|周|礼拜)[一二三四五六日天末1-7]"
    rf"|(?<![0-9]){_NUMBER}\s*(?:月|日|号(?!\s*{_COURT_SUFFIX}))"
    r"|(?<![0-9])[0-9]{1,4}[-/.][0-9]{1,2}(?:[-/.][0-9]{1,2})?(?![0-9])"
)
_MINUTES = r"(?:半|一刻|三刻|[0-9一二两三四五六七八九十]{1,3}\s*分?)?"
_CLOCK = (
    rf"(?:[0-9]{{1,2}}:[0-9]{{2}}"
    rf"|(?:凌晨|早上|上午|中午|下午|傍晚|晚上)?\s*{_NUMBER}\s*(?:点|时(?![间段长]))\s*{_MINUTES})"
)
_TIME = re.compile(rf"(?<![0-9]){_CLOCK}")
_TIME_RANGE = re.compile(rf"(?<![0-9])(?:{_CLOCK}|{_NUMBER})\s*(?:到|至|[-~–—])\s*{_CLOCK}")
_END_TIME = re.compile(rf"(?:结束时间\s*(?:是|为|[:=])?\s*{_CLOCK}|{_CLOCK}\s*(?:结束|截止))")
_COURT = re.compile(
    rf"(?<![0-9]){_NUMBER}\s*号\s*{_COURT_SUFFIX}"
    rf"|(?:桌号|场地号?)\s*(?:是|为|[:=])?\s*{_NUMBER}(?![0-9])(?:\s*号)?"
)
_SHORT_COURT = re.compile(rf"(?:选|就|改成)?\s*{_NUMBER}\s*号?\s*(?:吧|就行|即可)?")


def relative_date_reply(query: str, today: date) -> str | None:
    text = unicodedata.normalize("NFKC", query).strip().rstrip("。.!").strip()
    match = _DATE_REPLY.fullmatch(text)
    return (today + timedelta(days=_RELATIVE_DAYS[match[1]])).isoformat() if match else None


def booking_date_update(text: str, proposed, today: date) -> str | None:
    dates = list(_DATE.finditer(_COURT.sub("", text)))
    if len(dates) == 1 and (relative := dates[0]["relative"]):
        return (today + timedelta(days=_RELATIVE_DAYS[relative])).isoformat()
    return proposed if dates and isinstance(proposed, str) else None


def has_booking_date(text: str) -> bool:
    return _DATE.search(_COURT.sub("", text)) is not None


def has_booking_clock(text: str) -> bool:
    return _TIME.search(text) is not None


def has_booking_time_range(text: str) -> bool:
    return _TIME_RANGE.search(text) is not None


def ground_gym_updates(query: str, updates: dict, known: dict[str, str], today: date) -> dict:
    """Accept only newly supplied fields. Let the planner interpret free-form dates and clock times."""
    text = unicodedata.normalize("NFKC", query).strip().rstrip("。！!")
    fields = {}
    short_court = ("court_id" in updates and "date" not in updates
                   and "court_id" not in known and {"date", "start_time"} <= known.keys()
                   and _SHORT_COURT.fullmatch(text))
    if not short_court and (day := booking_date_update(text, updates.get("date"), today)):
        fields["date"] = day

    is_range = _TIME_RANGE.search(text) is not None
    if isinstance(updates.get("start_time"), str) and (is_range or _TIME.search(_END_TIME.sub("", text))):
        fields["start_time"] = updates["start_time"]
    if isinstance(updates.get("end_time"), str) and (is_range or _END_TIME.search(text)):
        fields["end_time"] = updates["end_time"]

    if "court_id" in updates and (short_court or _COURT.search(text)):
        court = updates["court_id"]
        if isinstance(court, str) or type(court) is int:
            fields["court_id"] = str(court)
    return fields
