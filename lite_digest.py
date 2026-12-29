"""AI Flow Lite: public feeds and Feishu only (Python standard library)."""
import hashlib
import html
import json
import os
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from xml.etree import ElementTree as ET

# Public sources already used by AI Flow; no user cookies or API keys.
BUILDER = "https://raw.githubusercontent.com/zarazhangrui/follow-builders/main/"
SOURCES = {
    "builder-x": BUILDER + "feed-x.json",
    "builder-blog": BUILDER + "feed-blogs.json",
    "builder-podcast": BUILDER + "feed-podcasts.json",
    "radar": "https://raw.githubusercontent.com/LearnPrompt/ai-news-radar/master/data/daily-brief.json",
    "rss": "https://rss.qiaomu.ai/api/entries?limit=40",
}
HISTORY = Path(".ai-flow-lite-seen.json")
FEISHU = "https://open.feishu.cn/open-apis"
NOW = datetime.now(timezone.utc)
LOOKBACK = timedelta(hours=36)
KEYWORDS = re.compile(r"\b(ai|llm|gpt|agent[s]?|artificial intelligence|machine learning|model[s]?|copilot|saas|product|startup[s]?)\b|人工智能|智能体|大模型|产品|自动化", re.I)


def fetch(url, payload=None, bearer=None):
    """Return a bounded public response; never log or include secrets in a URL."""
    headers = {"User-Agent": "AI-Flow-Lite/1.0", "Accept": "application/json, application/xml, text/xml, */*"}
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    with urlopen(Request(url, data=data, headers=headers), timeout=20) as response:
        content = response.read(16 * 1024 * 1024 + 1)
    if len(content) > 16 * 1024 * 1024:
        raise ValueError("Response is too large")
    return content


def clean(value, limit=180):
    if not isinstance(value, str):
        return ""
    value = html.unescape(re.sub(r"<[^>]+>", " ", value))
    value = re.sub(r"\s+", " ", value).strip()
    return value if len(value) <= limit else value[:limit - 1].rstrip() + "…"


def timestamp(value):
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000 if value > 10**10 else value, timezone.utc)
        if not isinstance(value, str) or not value:
            return None
        if value.isdigit():
            return timestamp(int(value))
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            parsed = parsedate_to_datetime(value)
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def canonical(value):
    try:
        parts = urlsplit(str(value or "").strip())
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            return ""
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                 if not k.lower().startswith("utm_") and k.lower() not in {"fbclid", "gclid", "mc_cid", "mc_eid"}]
        host = parts.netloc.lower()
        if parts.hostname in {"youtu.be", "www.youtu.be"}:
            return "https://www.youtube.com/watch?" + urlencode({"v": parts.path.strip("/")})
        if parts.hostname in {"youtube.com", "www.youtube.com", "m.youtube.com"} and parts.path == "/watch":
            video_id = dict(query).get("v")
            if video_id:
                return "https://www.youtube.com/watch?" + urlencode({"v": video_id})
        return urlunsplit((parts.scheme, host, parts.path.rstrip("/") or "/", urlencode(sorted(query)), ""))
    except ValueError:
        return ""


def item(title, summary, url, published, source, group, weight):
    published, url, title = timestamp(published), canonical(url), clean(title, 120)
    if not title or not url or published is None or not NOW - LOOKBACK <= published <= NOW + timedelta(minutes=10):
        return None
    summary = clean(summary)
    # Deterministic ranking favors original sources and AI/product-related subjects.
    score = weight + min(12, 3 * len(set(m.lower() for m in KEYWORDS.findall(title + " " + summary) if m)))
    if KEYWORDS.search(title + " " + summary):
        score += 5
    return dict(title=title, summary=summary, url=url, published=published,
                source=clean(source, 70), group=group, score=score)


def json_items(group, url):
    payload = json.loads(fetch(url))
    found = []
    if group == "builder-x":
        for builder in payload.get("x", []):
            for tweet in builder.get("tweets", []):
                found.append(item(tweet.get("text"), "", tweet.get("url"), tweet.get("createdAt"),
                                  builder.get("name") or builder.get("handle") or "Follow Builders", group, 55))
    elif group == "builder-blog":
        for row in payload.get("blogs", []):
            found.append(item(row.get("title"), row.get("description"), row.get("url"), row.get("publishedAt"),
                              row.get("name") or "Follow Builders 博客", group, 90))
    elif group == "builder-podcast":
        for row in payload.get("podcasts", []):
            # Only use public description metadata, not full transcripts.
            found.append(item(row.get("title"), row.get("description"), row.get("url"), row.get("publishedAt"),
                              row.get("name") or "Follow Builders 播客", group, 86))
    elif group == "radar":
        for row in payload.get("items", []):
            primary = row.get("primary_item") or {}
            found.append(item(row.get("title"), row.get("recommend_reason_zh") or primary.get("summary"),
                              row.get("primary_url") or row.get("url"), row.get("latest_at") or primary.get("published_at"),
                              "AI News Radar", group, 82))
    elif group == "rss":
        for row in payload.get("entries", []):
            found.append(item(row.get("titleZh") or row.get("title"), row.get("summaryZh") or row.get("summary"),
                              row.get("link"), row.get("published") or row.get("publishedTs"),
                              "QMReader · " + str(row.get("sourceId") or "RSS"), group, 70))
    return [row for row in found if row]


def youtube_items(channel):
    channel_id = channel.get("channel_id", "")
    if not re.fullmatch(r"UC[A-Za-z0-9_-]{22}", channel_id):
        return []
    root = ET.fromstring(fetch("https://www.youtube.com/feeds/videos.xml?" + urlencode({"channel_id": channel_id})))
    ns = {"a": "http://www.w3.org/2005/Atom", "media": "http://search.yahoo.com/mrss/"}
    found = []
    for entry in root.findall("a:entry", ns):
        link = entry.find("a:link[@rel='alternate']", ns)
        if link is not None:
            found.append(item(entry.findtext("a:title", default="", namespaces=ns),
                              entry.findtext("media:group/media:description", default="", namespaces=ns),
                              link.get("href"), entry.findtext("a:published", default="", namespaces=ns),
                              channel.get("name") or "YouTube", "youtube", 84))
    return [row for row in found if row]


def collect():
    # Each feed fails independently; never fall back to stale or invented content.
    channels = json.loads(Path("channels.example.json").read_text(encoding="utf-8"))
    found, healthy = [], 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = {pool.submit(json_items, group, url): group for group, url in SOURCES.items()}
        jobs.update({pool.submit(youtube_items, channel): "youtube" for channel in channels[:100]})
        for future in as_completed(jobs):
            try:
                rows = future.result()
                found.extend(rows)
                healthy += 1
                print(f"{jobs[future]}: {len(rows)} recent candidates")
            except Exception as error:
                print(f"{jobs[future]} unavailable: {type(error).__name__}")
    if not healthy:
        raise RuntimeError("All public sources failed")
    return found


def history_key(url):
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def load_history():
    if not HISTORY.exists():
        return {}
    previous = json.loads(HISTORY.read_text(encoding="utf-8"))
    cutoff = time.time() - 30 * 86400
    return {key: value for key, value in previous.items() if isinstance(value, (int, float)) and value >= cutoff}


def choose(rows, history):
    # Keep at most two per source group and seven in total. Dedupe across runs.
    selected, urls, titles, counts = [], set(), set(), Counter()
    for row in sorted(rows, key=lambda x: (x["score"], x["published"], x["url"]), reverse=True):
        key = history_key(row["url"])
        title_key = re.sub(r"[^\w]", "", row["title"].lower())
        if key in history or key in urls or title_key in titles or counts[row["group"]] >= 2:
            continue
        urls.add(key)
        titles.add(title_key)
        counts[row["group"]] += 1
        selected.append(row)
        if len(selected) == 7:
            break
    return selected


def feishu_post(path, payload, bearer=None):
    # Do not print response bodies or credentials, even on API errors.
    try:
        result = json.loads(fetch(FEISHU + path, payload, bearer))
    except HTTPError as error:
        raise RuntimeError(f"Feishu HTTP {error.code}") from None
    if result.get("code") != 0:
        raise RuntimeError(f"Feishu API error {result.get('code')}")
    return result


def send(text):
    app_id = os.environ.get("LITE_FEISHU_APP_ID", "")
    app_secret = os.environ.get("LITE_FEISHU_APP_SECRET", "")
    user_id = os.environ.get("LITE_FEISHU_USER_ID", "")
    if not app_id or not app_secret or not user_id.startswith("ou_"):
        raise RuntimeError("Missing Feishu App ID, App Secret or app-specific Open ID")
    token = feishu_post("/auth/v3/tenant_access_token/internal", {"app_id": app_id, "app_secret": app_secret})["tenant_access_token"]
    feishu_post("/im/v1/messages?receive_id_type=open_id", {"receive_id": user_id, "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False)}, token)
    print("Feishu private message accepted")


def main():
    if os.environ.get("TEST_ONLY", "").lower() == "true":
        send("AI Flow：飞书私聊连接测试成功。\n本应用不调用大模型或 YouTube Data API。")
        return
    history = load_history()
    selected = choose(collect(), history)
    if not selected:
        print("No new qualifying stories; no duplicate or empty message sent.")
    else:
        day = NOW.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        parts = [f"AI Flow 今日精选 · {day}", "公开来源摘要（规则筛选，无 AI 改写）"]
        for n, row in enumerate(selected, 1):
            lines = [f"{n}. {row['title']}", f"来源：{row['source']}"]
            if row["summary"] and row["summary"] != row["title"]:
                lines.append(row["summary"])
            lines.append(row["url"])
            parts.append("\n".join(lines))
        send("\n\n".join(parts))
        for row in selected:
            history[history_key(row["url"])] = time.time()
    # Cache only hashes and timestamps, after successful message delivery.
    HISTORY.write_text(json.dumps(history, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
