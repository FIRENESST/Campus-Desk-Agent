"""Read human-labelled case exports and their saved university notices."""

import json
import re
from datetime import date
from functools import lru_cache
from pathlib import Path


def _read(path, limit):
    with path.open("rb") as stream:
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise ValueError("case export exceeds size limit")
    return content.decode("utf-8-sig")


def _source(root, row, today):
    from app.core.official_urls import article_address

    if not isinstance(row, dict) or row.get("label") not in ("0", "1"):
        return None
    if not re.match(r"^human(?:$|[（(\s])", str(row.get("judge_source", "")), re.I):
        return None
    case_dir = row.get("case_dir")
    event = row.get("event")
    if not (isinstance(case_dir, str) and Path(case_dir).name == case_dir and case_dir not in {"", ".", ".."}
            and isinstance(event, str) and 0 < len(event.strip()) <= 150 and isinstance(row.get("url"), str)):
        return None
    address = article_address(row["url"])
    path = (root / case_dir / "text" / "official_notice.txt").resolve()
    if not address or not path.is_relative_to(root):
        return None
    header, separator, body = _read(path, 128_000).replace("\r\n", "\n").partition("\n\n")
    lines = header.strip().splitlines()
    if not separator or len(lines) != 3:
        return None
    title = lines[0].strip()
    day = re.fullmatch(r"发布时间\s*[：:]\s*(\d{4}-\d{2}-\d{2})\s*", lines[1])
    link = re.fullmatch(r"来源\s*[：:]\s*(\S+)\s*", lines[2])
    if not (0 < len(title) <= 240 and day and link and article_address(link[1]) == address):
        return None
    published = date.fromisoformat(day[1])
    if published > today or address.day and address.day != published:
        return None
    # Exported snapshots may repeat the page header and split table cells onto separate lines.
    # Keep complete source passages in the card. The full saved body is used for claim comparison.
    paragraphs = [line.strip() for line in body.splitlines() if len(line.strip()) >= 12
                  and line.strip() != title and "http" not in line and re.search(r"[。，；：！？]", line)
                  and not re.match(r"(?:发布时间|浏览次数|来源)[：:]", line)]
    if not paragraphs:
        return None
    quote = "\n…\n".join(paragraphs[:3])[:700]
    return {"event": event.strip(), "label": row["label"], "title": title, "url": address.url,
            "published": published.isoformat(), "quote": quote, "excerpt": body.strip(),
            "provenance": "official_article"}


def records():
    from app.core.config import DATA_DIR, now

    root = (DATA_DIR / "dataset").resolve()
    try:
        rows = json.loads(_read(root / "index.json", 4_000_000))
    except (OSError, ValueError, RecursionError):
        return []
    if not isinstance(rows, list):
        return []
    cases = []
    today = now().date()
    for row in rows:
        try:
            source = _source(root, row, today)
        except (OSError, ValueError, RuntimeError):
            continue
        if source:
            cases.append(source)
    return sorted(cases, key=lambda item: (item["published"], item["url"]), reverse=True)


def public_notice(case):
    return {field: case[field] for field in ("title", "url", "published", "quote", "provenance")}


@lru_cache(maxsize=256)
def _subjects(event):
    from app.analysis import assessment

    return frozenset((c["subject"], c["event"]) for c in assessment.assess(event)["claims"]
                     if not c.get("external_school"))


def _plain_question(text):
    from app.analysis.assessment import normalize

    text = normalize(text).strip(" 。?!")
    text = re.sub(r"^(?:(?:请问|听说|据说|网传|群里说|有人说|中传|中国传媒大学)[, ]*)+", "", text)
    text = re.sub(r"[, ]*(?:这?(?:是真(?:的)?吗|属实吗)|是真是假|对吗|吗|呢)$", "", text)
    return text.replace("是否", "").replace("是不是", "").rstrip(" 。?!")


def lookup(text, published, analysis):
    from app.analysis import assessment, school_scope, verification
    from app.core.config import now

    published = published or now().date().isoformat()
    day = assessment.reference_day(published)
    if not day or school_scope.mentions(assessment.normalize(text))[1]:
        return [], []
    claims = [c for c in analysis["claims"] if not c.get("external_school") and not c.get("manual")]
    scope = {(c["subject"], c["event"]) for c in claims}
    asks_for_notice = re.search(r"澄清|辟谣|官方(?:说明|通知|说法)|核实结果", text)
    related = []
    for case in records():
        if case["published"] > day.isoformat():
            continue
        subjects = _subjects(case["event"])
        if (scope & subjects or case["title"] in text or case["event"] in text
                or not claims and asks_for_notice and any(subject in text for subject, _ in subjects)):
            related.append(case)
    if not related:
        return [], []
    notices = {}
    for case in related:
        notices.setdefault(case["url"], public_notice(case))
    if len(notices) > 3:
        # Offer the most recent originals. A partial set cannot settle a conflict.
        return list(notices.values())[:3], []
    candidates = {c["key"]: c for c in claims if c["stance"] == "candidate"}
    matches = verification.compare(list(candidates.values())[:2], list({c["url"]: c for c in related}.values()),
                                   claim_published=published, policy_catalogue_checked=False)
    # An archive label belongs to its exact proposition. The parser can give an
    # identical key to a stronger claim, e.g. compulsory fees or a price increase.
    if len(claims) == 1 and claims[0]["stance"] == "candidate":
        wording = _plain_question(text)
        exact = [case for case in related if wording == _plain_question(case["event"])]
        if exact and len({case["label"] for case in exact}) == 1:
            key = claims[0]["key"]
            relation = "supported" if exact[0]["label"] == "0" else "refuted"
            existing = next((m for m in matches if m["key"] == key), None)
            if existing and existing["status"] == "insufficient" and not existing.get("pending_revisions"):
                existing.update(status=relation, evidence=[{**public_notice(exact[0]), "relation": relation}])
    comparisons = [{"key": match["key"], "status": match["status"], "evidence": match["evidence"]}
                   for match in matches if match["status"] in {"supported", "refuted", "conflicting"}
                   and not match.get("pending_revisions") and match.get("evidence")]
    return list(notices.values()), comparisons
