#!/usr/bin/env python3
"""CoreBrief RSS fetch → fact bullets → 1080x1080 card PNG → bundle JSON.

Zero-cost by default: Python stdlib + Pillow only (no API keys needed).
Optional: if GEMINI_API_KEY is set, headlines/bullets are polished by Gemini
REST API (facts-only prompt, JSON output) with clean fallback to RSS text.

Usage:
    python3 scripts/fetch_and_build.py --dry-run   # build only, state untouched
    python3 scripts/fetch_and_build.py             # also updates state/posted.json
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import email.utils
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import render_card  # noqa: E402

KST = ZoneInfo("Asia/Seoul")
UTC = dt.timezone.utc

OUTPUT_DIR = BASE_DIR / "output"
STATE_PATH = BASE_DIR / "state" / "posted.json"

SUBSCRIBE_KR = "https://corebriefkr.substack.com/subscribe"
SUBSCRIBE_GL = "https://corebriefgl.substack.com/subscribe"
SUBSCRIBE_KR_SHORT = "corebriefkr.substack.com"
SUBSCRIBE_GL_SHORT = "corebriefgl.substack.com"

FRESH_HOURS = 48
RELAXED_FRESH_HOURS = 168
KEEP_RUNS = 24          # keep last 24 bundles/cards (~6 days at 4 runs/day)
MAX_STATE_ENTRIES = 400

UA = "CoreBriefBot/1.0 (+https://github.com/kimnuo/corebrief-auto)"


# ---------------------------------------------------------------------------
# Feed definitions (all verified HTTP 200 on 2026-12-22)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Feed:
    source: str
    category: str
    url: str
    priority: float = 0.0
    fallback: bool = False
    lang: str = "kr"


KR_FEEDS = [
    Feed("연합뉴스", "경제", "https://www.yna.co.kr/rss/economy.xml", 2.0, False, "kr"),
    Feed("연합뉴스", "산업", "https://www.yna.co.kr/rss/industry.xml", 2.0, False, "kr"),
    Feed("연합뉴스", "최신", "https://www.yna.co.kr/rss/news.xml", 1.5, False, "kr"),
]
KR_FALLBACK_FEEDS = [
    Feed(
        "Google 뉴스", "AI·기술",
        "https://news.google.com/rss/search?q=%EC%9D%B8%EA%B3%B5%EC%A7%80%EB%8A%A5+OR+AI+OR+%EB%B0%98%EB%8F%84%EC%B2%B4&hl=ko&gl=KR&ceid=KR:ko",
        -1.0, True, "kr",
    ),
    Feed("Google 뉴스", "최신", "https://news.google.com/rss?hl=ko&gl=KR&ceid=KR:ko", -1.5, True, "kr"),
]

GL_FEEDS = [
    Feed("TechCrunch", "AI", "https://techcrunch.com/category/artificial-intelligence/feed/", 1.5, False, "gl"),
    Feed("CNBC", "Tech", "https://www.cnbc.com/id/19854910/device/rss/rss.html", 1.0, False, "gl"),
    Feed("CNBC", "Top", "https://www.cnbc.com/id/100003114/device/rss/rss.html", 0.5, False, "gl"),
    Feed("BBC", "World", "https://feeds.bbci.co.uk/news/world/rss.xml", 1.0, False, "gl"),
]
GL_FALLBACK_FEEDS = [
    Feed(
        "Google News", "AI",
        "https://news.google.com/rss/search?q=artificial+intelligence+OR+AI+OR+semiconductor+OR+technology&hl=en-US&gl=US&ceid=US:en",
        -1.0, True, "gl",
    ),
]


# ---------------------------------------------------------------------------
# HTTP helpers (stdlib only)
# ---------------------------------------------------------------------------
def http_get(url: str, timeout: int = 15, max_bytes: int = 2_500_000) -> tuple[bytes, str | None]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, text/html;q=0.8, */*;q=0.5",
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if getattr(resp, "status", 200) != 200:
            raise RuntimeError(f"HTTP {resp.status}")
        data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            data = data[:max_bytes]
        return data, resp.headers.get_content_charset()


def decode_html(data: bytes, charset: str | None) -> str:
    if charset:
        try:
            return data.decode(charset, errors="replace")
        except LookupError:
            pass
    head = data[:2048].decode("ascii", errors="ignore")
    m = re.search(r'charset=["\']?([\w-]+)', head, re.I)
    if m:
        try:
            return data.decode(m.group(1), errors="replace")
        except LookupError:
            pass
    return data.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------
@dataclass
class Item:
    lang: str
    source: str
    feed_category: str
    title: str
    link: str
    guid: str
    description: str
    published: dt.datetime  # timezone-aware UTC
    creator: str = ""
    priority: float = 0.0
    fallback: bool = False
    score: float = 0.0


# ---------------------------------------------------------------------------
# RSS / Atom parsing
# ---------------------------------------------------------------------------
def _strip_tags(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = html.unescape(html.unescape(s))
    return re.sub(r"\s+", " ", s).strip()


def _parse_pubdate(raw: str) -> dt.datetime | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        d = email.utils.parsedate_to_datetime(raw)
        if d.tzinfo is None:
            d = d.replace(tzinfo=UTC)
        return d.astimezone(UTC)
    except Exception:
        pass
    try:
        iso = raw.replace("Z", "+00:00")
        d = dt.datetime.fromisoformat(iso)
        if d.tzinfo is None:
            d = d.replace(tzinfo=UTC)
        return d.astimezone(UTC)
    except Exception:
        return None


def parse_feed(data: bytes, feed: Feed, now: dt.datetime) -> list[Item]:
    root = ET.fromstring(data)
    rtag = root.tag.split("}")[-1].lower()
    items: list[Item] = []

    if rtag == "feed":  # Atom fallback
        entries = [el for el in root.iter() if el.tag.split("}")[-1].lower() == "entry"]
        for el in entries:
            title = ""
            link = ""
            guid = ""
            summary = ""
            pub_raw = ""
            for child in el:
                tag = child.tag.split("}")[-1].lower()
                if tag == "title":
                    title = _strip_tags(child.text or "")
                elif tag == "link":
                    href = child.attrib.get("href", "")
                    rel = child.attrib.get("rel", "alternate")
                    if href and (rel == "alternate" or not link):
                        link = href
                elif tag == "id":
                    guid = (child.text or "").strip()
                elif tag in ("summary", "content"):
                    summary = _strip_tags(child.text or "")
                elif tag in ("published", "updated"):
                    pub_raw = child.text or ""
            pub = _parse_pubdate(pub_raw)
            if not title or not link or not pub:
                continue
            items.append(Item(feed.lang, feed.source, feed.category, title, link, guid or link,
                              summary, pub, "", feed.priority, feed.fallback))
        return items

    for el in root.findall(".//item"):
        title_raw = el.findtext("title") or ""
        title = _strip_tags(title_raw)
        link = (el.findtext("link") or "").strip()
        guid = (el.findtext("guid") or "").strip() or link
        desc_raw = el.findtext("description") or ""
        creator = (el.findtext("{http://purl.org/dc/elements/1.1/}creator") or "").strip()
        pub = _parse_pubdate(el.findtext("pubDate") or "")
        source_el = el.find("source")
        source_name = feed.source
        if source_el is not None and (source_el.text or "").strip():
            source_name = _strip_tags(source_el.text or feed.source)
        # Skip sponsored items (CNBC marks sponsored content)
        sponsored = el.findtext("{http://search.cnbc.com/rss/2.0/modules/siteContentMetadata}sponsored")
        if (sponsored or "").strip().lower() == "true":
            continue
        if not title or not link or not pub:
            continue

        desc_clean = _strip_tags(desc_raw)
        # Google News descriptions only echo "<title> source" — drop them
        if source_el is not None:
            desc_clean = ""
        items.append(Item(feed.lang, source_name, feed.category, title, link, guid,
                          desc_clean, pub, creator, feed.priority, feed.fallback))
    return items


def fetch_lang_items(feeds: list[Feed], now: dt.datetime) -> tuple[list[Item], list[str]]:
    items: list[Item] = []
    errors: list[str] = []

    def _job(feed: Feed):
        try:
            data, _ = http_get(feed.url, timeout=15)
            return feed, parse_feed(data, feed, now), None
        except Exception as exc:  # noqa: BLE001
            return feed, [], f"{feed.source}/{feed.category}: {exc}"

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(feeds))) as pool:
        for feed, got, err in pool.map(_job, feeds):
            if err:
                errors.append(err)
            else:
                items.extend(got)
    return items, errors


# ---------------------------------------------------------------------------
# Text cleanup & normalization
# ---------------------------------------------------------------------------
_LEAD_BRACKET = re.compile(
    r"^(?:\[(?:종합|속보|상보|1보|2보|3보|확대|정정|표|게시판|일지|사설|칼럼|인터뷰)\]\s*)+"
)
_LEAD_PAREN = re.compile(r"^\((?:종합|속보|상보|1보|2보|3보|확대|정정)\)\s*")
# 국문 기사 바이라인: "이상서 기자 =", "임수정 특파원 정주호 기자 =", "홍길동 선임기자 =" 등
# (원 기자명·특파원·선임기자 등 직함이 여러 명분 반복된 뒤 '=' 기호가 오는 형태)
# 중첩 수량자 없이 선형 시간으로 매칭한다 (기존 (?:...)* 형태는 '='가 없는 긴 문장에서
# 지수적 백트래킹으로 멈추는 문제가 있었음). 반복 횟수도 6명으로 제한.
_KR_BYLINE = re.compile(
    r"^\s*(?:[가-힣]{2,4}\s*(?:(?:선임|수석|전문|책임|객원)\s*){0,2}(?:기자|특파원|통신원)\s*[·,/]?\s*){1,6}"
    r"[=＝]\s*"
)


def clean_title(raw: str, source: str = "") -> str:
    t = html.unescape(html.unescape(raw or "")).strip()
    if source:
        for sep in (" - ", " — ", " | ", " – "):
            suffix = sep + source
            if t.endswith(suffix):
                t = t[: -len(suffix)].rstrip()
    t = _LEAD_BRACKET.sub("", t)
    t = re.sub(r"^(?:\[[^\[\]]{1,20}\]\s*)+", "", t)   # [2027 경제정책] 등 머리말 태그
    t = _LEAD_PAREN.sub("", t)
    t = t.replace("...", "…")
    t = re.sub(r"\s+", " ", t).strip()
    return t


def clean_description(raw: str, lang: str) -> str:
    t = html.unescape(html.unescape(raw or "")).strip()
    if lang == "kr":
        t = re.sub(r"^\([^)]{1,14}\)\s*", "", t)            # (서울=연합뉴스)
        if "=" in t[:80] or "＝" in t[:80]:
            t = _KR_BYLINE.sub("", t)                       # 이상서 기자 = / 임수정 특파원 정주호 기자 =
    t = re.sub(r"\s+", " ", t).strip()
    return t


def norm_url(u: str) -> str:
    try:
        p = urllib.parse.urlsplit(u.strip())
        host = p.netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        path = p.path.rstrip("/")
        return f"{p.scheme.lower()}://{host}{path}"
    except Exception:
        return u.strip().lower()


def norm_guid(g: str) -> str:
    return (g or "").strip().lower()


def norm_title(t: str) -> str:
    return re.sub(r"[^0-9a-z가-힣]+", "", (t or "").lower())


def item_keys(item: Item) -> list[str]:
    keys = []
    if item.link:
        keys.append("url:" + norm_url(item.link))
    if item.guid:
        keys.append("guid:" + norm_guid(item.guid))
    nt = norm_title(item.title)
    if nt:
        keys.append("title:" + nt)
    return keys


def item_dedup_key(item: Item) -> str:
    return "url:" + norm_url(item.link) if item.link else "title:" + norm_title(item.title)


# ---------------------------------------------------------------------------
# Scoring: factual / recent / AI-tech-economy-policy, no clickbait
# ---------------------------------------------------------------------------
KR_POS: list[tuple[str, int]] = [
    ("인공지능", 5), ("AI", 4), ("에이아이", 3), ("반도체", 5), ("데이터센터", 4), ("클라우드", 3),
    ("로봇", 3), ("배터리", 3), ("이차전지", 3), ("전기차", 3), ("자율주행", 3), ("빅테크", 4),
    ("네이버", 3), ("카카오", 3), ("삼성전자", 4), ("SK하이닉스", 4), ("엔비디아", 4), ("TSMC", 4),
    ("소프트웨어", 2), ("플랫폼", 3), ("사이버", 3), ("보안", 2), ("양자", 3), ("우주", 2),
    ("스타트업", 3), ("벤처", 2), ("기술", 2), ("특허", 2), ("R&D", 2), ("GPU", 4),
    ("챗GPT", 4), ("ChatGPT", 4), ("제미나이", 3), ("오픈AI", 4), ("앤트로픽", 4),
    ("금리", 4), ("물가", 4), ("GDP", 4), ("성장률", 4), ("수출", 4), ("무역", 3), ("환율", 3),
    ("예산", 4), ("세제", 3), ("정책", 4), ("국회", 3), ("법안", 3), ("개정", 2), ("시행", 2),
    ("금융", 3), ("투자", 3), ("증시", 2), ("코스피", 3), ("코스닥", 2), ("실적", 3), ("매출", 3),
    ("영업이익", 3), ("고용", 3), ("일자리", 3), ("최저임금", 2), ("가계부채", 2), ("한국은행", 3),
    ("기재부", 3), ("재정경제부", 3), ("산업부", 2), ("공정위", 2), ("관세", 3), ("통상", 2),
    ("국무회의", 3), ("정부", 2), ("대통령", 2), ("장관", 2), ("투입", 2), ("확대", 2),
    ("보건복지부", 2), ("행정안전부", 2), ("교육부", 2), ("중소벤처기업부", 3), ("중기부", 2),
    ("금융위", 3), ("금융위원회", 3), ("공공기관", 2), ("수소", 2), ("에너지", 2), ("기후", 2),
]
KR_BAN_TITLE = [
    "부고", "별세", "발인", "장례", "프로야구", "KBO", "MLB", "축구", "배구", "농구", "골프", "야구",
    "e스포츠", "아이돌", "걸그룹", "보이그룹", "드라마", "영화", "예능", "콘서트", "뮤지컬", "열애",
    "결혼", "이혼", "파경", "연예", "월드컵", "올림픽", "날씨", "운세", "사설", "칼럼", "기고",
    "[부고]", "[인사]", "[동정]", "[게시판]", "[표]", "[일지]", "[사진]", "[포토]", "맛집", "여행",
    "리에트", "패션", "뷰티", "웹툰", "오늘의 운세", "인사말", "신년사",
]

GL_POS: list[tuple[str, int]] = [
    ("artificial intelligence", 5), ("AI", 4), ("OpenAI", 4), ("Anthropic", 4), ("ChatGPT", 3),
    ("Nvidia", 4), ("chip", 4), ("chips", 3), ("semiconductor", 4), ("semiconductors", 3),
    ("data center", 3), ("data centers", 3), ("robot", 3), ("robots", 3), ("robotics", 3),
    ("LLM", 4), ("model", 2), ("models", 2), ("cybersecurity", 3), ("cyber", 2),
    ("software", 3), ("cloud", 3), ("startup", 2), ("quantum", 3), ("space", 2),
    ("technology", 2), ("tech", 2), ("Google", 2), ("Microsoft", 3), ("Meta", 2), ("Apple", 2),
    ("Amazon", 2), ("Tesla", 2), ("Fed", 3), ("Federal Reserve", 3), ("inflation", 3),
    ("interest rate", 3), ("rates", 2), ("GDP", 3), ("economy", 3), ("economic", 2),
    ("trade", 3), ("tariff", 4), ("tariffs", 4), ("oil", 2), ("prices", 2), ("jobs", 2),
    ("unemployment", 2), ("budget", 3), ("Congress", 3), ("Senate", 3), ("House", 2),
    ("Trump", 3), ("president", 2), ("government", 2), ("law", 2), ("bill", 3),
    ("parliament", 2), ("sanctions", 3), ("election", 2), ("policy", 3), ("court", 2),
    ("China", 3), ("Korea", 2), ("Japan", 2), ("export", 3), ("exports", 3), ("ban", 2),
    ("deal", 2), ("earnings", 3), ("revenue", 3), ("merger", 2), ("acquisition", 2),
    ("CEO", 2), ("battery", 3), ("EV", 3), ("electric vehicle", 3), ("energy", 2),
    ("climate", 2), ("Ukraine", 2), ("NATO", 2), ("military", 2), ("defense", 2), ("defence", 2),
]
GL_BAN_TITLE = [
    "cramer", "what to watch", "best deals", "gift guide", "horoscope", "lottery", "recipe",
    "box office", "i tried", "hands-on", "review:", "sponsored", "obituary", "football",
    "soccer", "basketball", "baseball", "golf", "tennis", "cricket", "celebrity", "royal",
    "kardashian", "weather forecast", "fashion", "beauty", "travel guide", "horoscope",
]


def _kw_hit(text: str, kw: str) -> bool:
    if kw.isascii():
        return re.search(r"(?<![A-Za-z])" + re.escape(kw) + r"(?![A-Za-z])", text, re.I) is not None
    return kw in text


def count_hits(text: str, kws: list[tuple[str, int]]) -> int:
    total = 0
    for kw, w in kws:
        if _kw_hit(text, kw):
            total += w
    return total


def score_item(item: Item, now: dt.datetime, fresh_hours: int) -> float | None:
    lang = item.lang
    title = item.title
    tl = title.lower()
    banned = KR_BAN_TITLE if lang == "kr" else GL_BAN_TITLE
    if any(b.lower() in tl for b in banned):
        return None
    age_h = max(0.0, (now - item.published).total_seconds() / 3600.0)
    if age_h > fresh_hours:
        return None
    kws = KR_POS if lang == "kr" else GL_POS
    desc = item.description or ""
    score = count_hits(title, kws) * 2.5 + count_hits(desc, kws) * 1.0
    score += max(0.0, 36.0 - age_h) * 0.15
    score += min(len(desc), 140) / 70.0
    score += item.priority
    if item.fallback:
        score -= 2.0
    return score


def dedupe_items(items: list[Item]) -> list[Item]:
    seen: dict[str, Item] = {}
    merged: list[Item] = []
    for it in items:
        key = item_dedup_key(it)
        if key in seen:
            prev = seen[key]
            # keep richer description / higher priority
            if len(it.description) > len(prev.description):
                prev.description = it.description
            if it.priority > prev.priority:
                prev.priority = it.priority
                prev.feed_category = it.feed_category
            continue
        seen[key] = it
        merged.append(it)
    return merged


def select_item(
    items: list[Item],
    now: dt.datetime,
    posted_keys: set[str],
    exclude_keys: set[str] | None = None,
) -> Item | None:
    exclude_keys = exclude_keys or set()
    for fresh in (FRESH_HOURS, RELAXED_FRESH_HOURS):
        best: Item | None = None
        for it in items:
            if exclude_keys:
                if any(k in exclude_keys for k in item_keys(it)):
                    continue
        for it in items:
            if any(k in posted_keys or k in exclude_keys for k in item_keys(it)):
                continue
            sc = score_item(it, now, fresh)
            if sc is None:
                continue
            if best is None or sc > best.score:
                it.score = sc
                best = it
        if best is not None:
            return best
    return None


# ---------------------------------------------------------------------------
# Article body enrichment (best-effort; RSS remains the source of truth)
# ---------------------------------------------------------------------------
_TAG_RE = re.compile(r"<[^>]+>")
_JUNK_RE = re.compile(
    r"저작권|무단\s*전재|제보\s*=|©|copyright|all rights reserved|skip to content|sign\s*(?:in|up)|"
    r"log\s?in|newsletter|subscribe|advertisement|sponsored|관련기사|많이\s*본|이미지\s*확대|"
    r"자료사진|촬영\s*=|재판매\s*및\s*DB\s*금지|follow us|download the|welcome to|menu|watchlist|"
    r"livestream|terms of|privacy policy|cookie",
    re.I,
)
_TIME_BYLINE_RE = re.compile(
    r"\d{1,2}:\d{2}\s*(?:am|pm)?\s*(?:pst|pdt|est|edt|gmt|utc|kst)\b|·\s*(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+\d{1,2}",
    re.I,
)

_ABBREVIATIONS = [
    "U.S.", "U.K.", "E.U.", "Mr.", "Mrs.", "Ms.", "Dr.", "Prof.", "Sr.", "Jr.", "Inc.", "Corp.",
    "Ltd.", "Co.", "No.", "vs.", "etc.", "e.g.", "i.e.", "a.m.", "p.m.", "St.", "Gen.", "Sen.",
    "Rep.", "Gov.",
]
_ABBR_RE = re.compile("|".join(re.escape(a) for a in _ABBREVIATIONS))


def split_sentences(text: str) -> list[str]:
    def _protect(m: re.Match) -> str:
        return m.group(0).replace(".", "\u2024")

    protected = _ABBR_RE.sub(_protect, text or "")
    parts = re.split(r'(?<=[.!?。])\s+(?=[가-힣A-Za-z0-9"\'“”‘’(\[])', protected)
    out = [p.replace("\u2024", ".").strip() for p in parts if p.strip()]
    return out


def extract_article_paragraphs(html_text: str, lang: str, max_paras: int = 8) -> list[str]:
    paras: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(r"<p(?:\s[^>]*)?>(.*?)</p>", html_text, re.S | re.I):
        inner = re.sub(r"<br\s*/?>", " ", m.group(1), flags=re.I)
        text = _TAG_RE.sub("", inner)          # keep "China's" intact when tags wrap a word
        text = html.unescape(text)
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) < (35 if lang == "kr" else 55) or len(text) > 1500:
            continue
        if not re.search(r'[.!?。…]["”’\')\]]?$', text):
            continue
        if _JUNK_RE.search(text) or _TIME_BYLINE_RE.search(text):
            continue
        key = norm_title(text)[:80]
        if key in seen:
            continue
        seen.add(key)
        paras.append(text)
        if len(paras) >= max_paras:
            break
    return paras


def fetch_article_text(item: Item, timeout: int = 10) -> list[str]:
    url = item.link
    if not url.startswith("http") or "news.google.com" in url:
        return []
    try:
        data, charset = http_get(url, timeout=timeout, max_bytes=2_000_000)
    except Exception as exc:  # noqa: BLE001
        print(f"[corebrief] article fetch failed ({exc}); using RSS text only")
        return []
    return extract_article_paragraphs(decode_html(data, charset), item.lang)


# ---------------------------------------------------------------------------
# Facts & category extraction (default: facts strictly from source text)
# ---------------------------------------------------------------------------
def _clean_sentence(s: str) -> str:
    s = html.unescape(s or "")
    s = s.replace("\u00a0", " ").replace("\u200b", "")
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"^[·•▲▶\-–—]\s*", "", s)
    return s


def _sentence_key(s: str) -> str:
    return re.sub(r"[^0-9a-z가-힣]+", "", s.lower())[:60]


def _token_overlap(a: str, b: str) -> float:
    ta = set(re.findall(r"[0-9A-Za-z가-힣]{2,}", a.lower()))
    tb = set(re.findall(r"[0-9A-Za-z가-힣]{2,}", b.lower()))
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(1, min(len(ta), len(tb)))


def _clean_source_sentence(s: str, lang: str) -> str:
    s = _clean_sentence(s)
    if lang == "kr":
        # article paragraphs often start with "(세종=연합뉴스) 홍길동 기자 = "
        s = re.sub(r"^\([^)]{1,14}\)\s*", "", s)
        if "=" in s[:80] or "＝" in s[:80]:
            s = _KR_BYLINE.sub("", s)
    return s.strip()


def _finalize_sentence(s: str, lang: str) -> str | None:
    """Normalize sentence ending. Returns None for truncated / unusable fragments."""
    s = s.strip()
    if not s:
        return None
    had_ellipsis = s.endswith("...") or s.endswith("…")
    if had_ellipsis:
        s = s.rstrip(".…").strip()
    if not s:
        return None
    # unclosed parentheses / quotes means the feed text was cut mid-phrase
    if s.count("(") > s.count(")") or s.count("“") > s.count("”"):
        return None
    if re.search(r'[.!?。]["”’\')\]]?$', s):
        return s
    if had_ellipsis:
        # Accept only when the remaining text ends like a complete clause
        if re.search(r'(?:다|요|함|음|됨|임)$', s) or s[-1] in ')"”’]':
            return s + "."
        return None
    # RSS summaries sometimes omit the final period (e.g. CNBC) — add it
    if len(s) >= (20 if lang == "kr" else 30):
        return s + "."
    return None


def build_plain_facts(
    item: Item,
    source_name: str,
    headline: str,
    paragraphs: list[str],
    pub_kst: dt.datetime,
) -> list[str]:
    lang = item.lang
    min_len = 16 if lang == "kr" else 38
    max_len = 155 if lang == "kr" else 290
    prefer_max = 112 if lang == "kr" else 200

    raw_pool: list[str] = []
    # Article body first (its opening paragraph is the full lead), then RSS summary.
    for p in paragraphs:
        raw_pool.extend(split_sentences(p))
    desc = clean_description(item.description, lang)
    if desc:
        raw_pool.extend(split_sentences(desc))

    # de-duplicate candidate sentences, keep original order
    sentences: list[str] = []
    seen: set[str] = set()
    for raw in raw_pool:
        s = _clean_source_sentence(raw, lang)
        if not s or s[0] in '"“”\'‘’':   # quote-only sentences are not neutral bullets
            continue
        s = _finalize_sentence(s, lang)
        if not s:
            continue
        if len(s) < min_len or len(s) > max_len:
            continue
        if _JUNK_RE.search(s) or _TIME_BYLINE_RE.search(s):
            continue
        k = _sentence_key(s)
        if not k or k in seen:
            continue
        if _token_overlap(s, headline) >= 0.92:
            continue
        seen.add(k)
        sentences.append(s)

    # Prefer concise sentences first; keep the lead (first) sentence
    chosen: list[str] = []
    chosen_keys: list[str] = []

    def _try_add(s: str) -> bool:
        k = _sentence_key(s)
        if not k:
            return False
        if any(k == ck or (len(k) > 25 and (k in ck or ck in k)) for ck in chosen_keys):
            return False
        chosen.append(s)
        chosen_keys.append(k)
        return True

    if sentences:
        _try_add(sentences[0])
        for s in sentences[1:]:
            if len(chosen) >= 3:
                break
            if len(s) <= prefer_max:
                _try_add(s)
        for s in sentences[1:]:
            if len(chosen) >= 3:
                break
            _try_add(s)

    # Fallback fillers (only if source text yielded fewer than 3 facts)
    if len(chosen) < 3:
        segments = [seg.strip(" -–—·") for seg in re.split(r"…|\.{3}|\s[:]\s", headline) if seg.strip()]
        if len(segments) > 1:
            for seg in segments[1:]:
                if len(chosen) >= 3:
                    break
                if len(seg) >= (6 if lang == "kr" else 12):
                    frag = seg if seg.endswith((".", "!", "?")) else seg + "."
                    _try_add(frag)
        if len(chosen) < 3:
            if lang == "kr":
                _try_add(f"{source_name}, {pub_kst:%Y-%m-%d %H:%M} KST 보도.")
                _try_add(f"원문 기사 출처: {source_name}.")
                _try_add("자세한 내용은 원문 기사(댓글 링크)에서 확인할 수 있습니다.")
            else:
                _try_add(f"Reported by {source_name} on {pub_kst:%b %d, %Y}.")
                _try_add(f"Primary source: {source_name}.")
                _try_add("Full details are in the original article (link in reply).")

    return chosen[:3]


KR_CATEGORY_RULES: list[tuple[str, list[str]]] = [
    ("AI · 테크", ["인공지능", "AI", "반도체", "데이터센터", "클라우드", "로봇", "배터리", "이차전지",
                  "전기차", "자율주행", "빅테크", "네이버", "카카오", "삼성전자", "SK하이닉스", "엔비디아",
                  "TSMC", "소프트웨어", "플랫폼", "사이버", "양자", "GPU", "챗GPT", "ChatGPT", "오픈AI",
                  "앤트로픽", "제미나이", "기술", "특허", "R&D"]),
    ("경제 · 정책", ["금리", "물가", "GDP", "성장률", "수출", "무역", "환율", "예산", "세제", "금융",
                    "투자", "증시", "코스피", "코스닥", "실적", "매출", "영업이익", "고용", "일자리",
                    "최저임금", "가계부채", "한국은행", "기재부", "재정경제부", "공정위", "관세", "국무회의",
                    "금융위", "금융위원회", "경제", "경제정책", "내수", "성장", "복병", "호황", "불황",
                    "지출", "재정", "통화"]),
    ("산업 · 기업", ["기업", "공장", "수주", "인수", "합병", "계약", "산업", "중소기업", "중소벤처기업부",
                    "중기부", "벤처", "스타트업", "수소", "에너지"]),
    ("정치 · 정책", ["국회", "법안", "대통령", "장관", "여당", "야당", "정부", "개정", "시행", "정책"]),
    ("사회 · 정책", ["교육", "복지", "의료", "보건", "환경", "기후", "재난", "경찰", "검찰", "소송",
                    "교육부", "보건복지부", "행정안전부"]),
    ("세계 · 국제", ["미국", "중국", "일본", "유럽", "러시아", "우크라이나", "이란", "외교", "정상회담"]),
]
GL_CATEGORY_RULES: list[tuple[str, list[str]]] = [
    ("AI · TECH", ["AI", "artificial intelligence", "OpenAI", "Anthropic", "ChatGPT", "Nvidia", "chip",
                   "chips", "semiconductor", "data center", "robot", "robotics", "LLM", "cyber",
                   "cybersecurity", "software", "cloud", "startup", "quantum", "tech", "technology",
                   "Google", "Microsoft", "Apple", "Tesla", "Meta", "Amazon", "silicon"]),
    ("MARKETS · ECONOMY", ["Fed", "Federal Reserve", "inflation", "interest rate", "rates", "GDP",
                           "economy", "economic", "trade", "tariff", "tariffs", "oil", "prices", "jobs",
                           "unemployment", "budget", "earnings", "revenue", "merger", "acquisition", "stocks",
                           "markets"]),
    ("WORLD · POLICY", ["Congress", "Senate", "House", "Trump", "president", "government", "law", "bill",
                        "bills", "parliament", "sanctions", "election", "policy", "court", "China", "Ukraine",
                        "NATO", "military", "defense", "defence", "export", "exports", "export control",
                        "ban", "White House", "vote", "legislation"]),
    ("BUSINESS", ["company", "CEO", "deal", "shares", "stock", "investor", "investment", "startup"]),
]


def infer_category(title_text: str, body_text: str, lang: str) -> str:
    """Weighted keyword category inference (title hits count 3x body hits)."""
    rules = KR_CATEGORY_RULES if lang == "kr" else GL_CATEGORY_RULES
    best, best_score = ("주요 뉴스" if lang == "kr" else "WORLD · BRIEF"), 0
    for name, kws in rules:
        sc = 0
        for kw in kws:
            if _kw_hit(title_text, kw):
                sc += 3
            if _kw_hit(body_text, kw):
                sc += 1
        if sc > best_score:
            best, best_score = name, sc
    return best


# ---------------------------------------------------------------------------
# Optional Gemini REST polish (facts-only prompt, strict JSON)
# ---------------------------------------------------------------------------
def _gemini_once(model: str, api_key: str, prompt: str, timeout: int = 45) -> dict:
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{urllib.parse.quote(model)}:generateContent?key={urllib.parse.quote(api_key)}"
    )
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "object",
                "properties": {
                    "headline": {"type": "string"},
                    "category": {"type": "string"},
                    "facts": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["headline", "category", "facts"],
            },
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    text = payload["candidates"][0]["content"]["parts"][0]["text"]
    return json.loads(text)


def gemini_polish(item: Item, headline: str, facts: list[str], paragraphs: list[str]) -> dict | None:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("[corebrief] Gemini polish: skipped (GEMINI_API_KEY not set)")
        return None
    lang = item.lang
    body_excerpt = "\n".join(paragraphs)[:3000]
    summary = clean_description(item.description, lang)
    if lang == "kr":
        prompt = (
            "너는 한국 뉴스 브리핑 '코어브리프'의 팩트 전용 편집자다.\n"
            "아래 기사 텍스트에 명시된 사실만으로 카드뉴스 내용을 정리하라.\n\n"
            "규칙:\n"
            "- 제공된 텍스트에 없는 내용은 절대 추가하지 말 것 (추측·전망·해석·의견·수사적 표현 금지).\n"
            "- 숫자, 고유명사, 기관명은 원문 표기를 그대로 유지.\n"
            "- 모든 출력은 한국어.\n"
            "- headline: 중립적이고 사실적인 제목, 45자 이내, 낚시성 표현 금지.\n"
            "- category: 다음 중 하나만 — \"경제 · 정책\", \"AI · 테크\", \"산업 · 기업\", \"정치 · 정책\", \"사회 · 정책\", \"세계 · 국제\", \"주요 뉴스\"\n"
            "- facts: 정확히 3개의 짧은 사실 불릿. 각 90자 이내, '~다.'로 끝나는 완결 문장. 번호·기호 없이.\n"
            "- 반드시 아래 형식의 JSON 객체 하나만 출력.\n"
            "{\"headline\": \"...\", \"category\": \"...\", \"facts\": [\"...\", \"...\", \"...\"]}\n\n"
            f"[제목]\n{item.title}\n\n[요약]\n{summary}\n\n[본문 발췌]\n{body_excerpt}\n"
        )
    else:
        prompt = (
            "You are the facts-only editor of 'CoreBrief Global', an English news briefing.\n"
            "Summarize the article below using ONLY facts stated in the provided text.\n\n"
            "Rules:\n"
            "- Never add anything not present in the text (no speculation, forecasts, interpretation, opinion, or rhetoric).\n"
            "- Keep numbers, proper nouns and organization names exactly as written.\n"
            "- All output in English.\n"
            "- headline: neutral, factual, max 80 characters, no clickbait.\n"
            "- category: exactly one of \"AI · TECH\", \"MARKETS · ECONOMY\", \"WORLD · POLICY\", \"BUSINESS\", \"WORLD · BRIEF\"\n"
            "- facts: exactly 3 short factual bullets, max 160 characters each, complete sentences ending with a period, no numbering or symbols.\n"
            "- Output only one JSON object in this format.\n"
            "{\"headline\": \"...\", \"category\": \"...\", \"facts\": [\"...\", \"...\", \"...\"]}\n\n"
            f"[Title]\n{item.title}\n\n[Summary]\n{summary}\n\n[Article excerpt]\n{body_excerpt}\n"
        )

    models = []
    env_model = os.environ.get("GEMINI_MODEL", "").strip()
    if env_model:
        models.append(env_model)
    for m in ("gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash"):
        if m not in models:
            models.append(m)

    for model in models:
        try:
            data = _gemini_once(model, api_key, prompt)
        except Exception as exc:  # noqa: BLE001
            print(f"[corebrief] Gemini polish failed on {model}: {exc}")
            continue
        if not isinstance(data, dict):
            continue
        hl = str(data.get("headline", "")).strip()
        cat = str(data.get("category", "")).strip()
        fs = data.get("facts")
        if not hl or not isinstance(fs, list) or len(fs) < 3:
            print(f"[corebrief] Gemini polish rejected ({model}): invalid shape")
            continue
        fs = [str(x).strip() for x in fs if str(x).strip()][:3]
        hl_max = 60 if lang == "kr" else 100
        f_max = 170 if lang == "kr" else 280
        if len(fs) != 3 or len(hl) > hl_max or any(len(x) > f_max for x in fs):
            print(f"[corebrief] Gemini polish rejected ({model}): length limits")
            continue
        print(f"[corebrief] Gemini polish: applied ({model})")
        return {"headline": hl, "category": cat, "facts": fs}
    print("[corebrief] Gemini polish: failed, falling back to RSS extraction")
    return None


# ---------------------------------------------------------------------------
# Captions / replies
# ---------------------------------------------------------------------------
def build_threads_caption(headline: str, facts: list[str], now_kst: dt.datetime, limit: int = 500) -> str:
    wd = "월화수목금토일"[now_kst.weekday()]
    header = f"코어브리프 | {now_kst.month}.{now_kst.day}({wd}) 핵심 3줄"
    marks = ["①", "②", "③"]

    def render(fs: list[str], footer: bool) -> str:
        lines = [header, "", headline, ""]
        for m, f in zip(marks, fs):
            lines.append(f"{m} {f}")
        lines.append("")
        if footer:
            lines.append("사실 기반 요약 · 해석 배제")
        lines.append(f"구독: {SUBSCRIBE_KR}")
        return "\n".join(lines)

    text = render(facts, True)
    if len(text) <= limit:
        return text
    text = render(facts, False)
    if len(text) <= limit:
        return text
    fs = list(facts)
    for _ in range(60):
        if len(render(fs, False)) <= limit:
            break
        i = max(range(len(fs)), key=lambda k: len(fs[k]))
        if len(fs[i]) <= 28:
            break
        fs[i] = fs[i][:-8].rstrip() + "…"
    return render(fs, False)[:limit]


def build_threads_reply(item: Item, source_name: str, pub_kst: dt.datetime) -> str:
    title = clean_title(item.title, source_name)
    return (
        f"출처: {source_name} ({pub_kst:%Y-%m-%d %H:%M} KST)\n"
        f"원문: {item.link}\n"
        f"제목: {title}\n"
        f"구독: {SUBSCRIBE_KR}"
    )


def build_x_caption(headline: str, facts: list[str], limit: int = 280) -> str:
    def render(fs: list[str]) -> str:
        return headline + "\n\n" + "\n".join(f"• {f}" for f in fs)

    text = render(facts)
    if len(text) <= limit:
        return text
    fs = list(facts)
    for _ in range(80):
        if len(render(fs)) <= limit:
            return render(fs)
        j = max(range(len(fs)), key=lambda k: len(fs[k]))
        if len(fs[j]) <= 22:
            break
        trimmed = fs[j].rsplit(" ", 1)[0].rstrip(".,;:") if " " in fs[j] else fs[j]
        if len(trimmed) >= len(fs[j]):
            trimmed = fs[j][:-8]
        fs[j] = trimmed + "…"
    # last resort: headline + very short bullets
    if len(render(fs)) <= limit:
        return render(fs)
    avail = max(12, (limit - len(headline) - 10) // max(1, len(fs)) - 4)
    short = [(f[:avail].rsplit(" ", 1)[0] if " " in f[:avail] else f[:avail]).rstrip(".,;:") + "…" for f in facts]
    out = render(short)
    return out[:limit]


def build_x_reply(item: Item, source_name: str, pub_kst: dt.datetime) -> str:
    return (
        f"Source: {source_name} ({pub_kst:%b %d, %Y})\n"
        f"Article: {item.link}\n"
        f"Subscribe: {SUBSCRIBE_GL}"
    )


# ---------------------------------------------------------------------------
# Card configs
# ---------------------------------------------------------------------------
def kr_card_cfg(headline: str, facts: list[str], category: str, source_name: str,
                pub_kst: dt.datetime, now_kst: dt.datetime) -> dict:
    return {
        "theme": "kr",
        "logo": "assets/logo-kr.png",
        "brand": "코어브리프",
        "brand_sub": "데일리 팩트 · AI 브리핑",
        "date": now_kst.strftime("%Y.%m.%d"),
        "category": category,
        "kicker": "핵심 3줄 요약",
        "headline": headline,
        "facts": facts,
        "source": f"출처: {source_name} ({pub_kst:%Y-%m-%d %H:%M} KST)",
        "disclaimer": "사실 기반 요약 · 해석 배제",
        "cta": f"구독: {SUBSCRIBE_KR_SHORT}",
    }


def gl_card_cfg(headline: str, facts: list[str], category: str, source_name: str,
                pub_kst: dt.datetime, now_kst: dt.datetime) -> dict:
    return {
        "theme": "gl",
        "logo": "assets/logo-gl.png",
        "brand": "CoreBrief Global",
        "brand_sub": "Fact-based AI & World Brief",
        "date": now_kst.strftime("%b %d, %Y").upper(),
        "category": category,
        "kicker": "3-BULLET BRIEF",
        "headline": headline,
        "facts": facts,
        "source": f"Source: {source_name} ({pub_kst:%b %d, %Y})",
        "disclaimer": "Facts only · Primary source linked",
        "cta": SUBSCRIBE_GL_SHORT,
    }


# ---------------------------------------------------------------------------
# State (state/posted.json)
# ---------------------------------------------------------------------------
def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("posted"), list):
                return data
        except Exception as exc:  # noqa: BLE001
            print(f"[corebrief] state read failed ({exc}); starting fresh")
    return {"version": 1, "updated_at": None, "posted": []}


def posted_key_set(state: dict) -> set[str]:
    keys: set[str] = set()
    for entry in state.get("posted", []):
        for k in entry.get("keys", []):
            keys.add(k)
    return keys


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(STATE_PATH)


# ---------------------------------------------------------------------------
# Output pruning (keep repo small)
# ---------------------------------------------------------------------------
def prune_old_outputs(keep: int = KEEP_RUNS) -> list[str]:
    bundles = sorted(OUTPUT_DIR.glob("*-bundle.json"))
    removed: list[str] = []
    if len(bundles) <= keep:
        return removed
    for old in bundles[:-keep]:
        stem = old.name[: -len("-bundle.json")]
        for p in (old, OUTPUT_DIR / f"{stem}-kr.png", OUTPUT_DIR / f"{stem}-gl.png",
                  OUTPUT_DIR / f"{stem}-kr.jpg"):
            if p.exists():
                try:
                    p.unlink()
                    removed.append(p.name)
                except OSError:
                    pass
    return removed


def save_kr_card_jpeg(png_path: Path, quality: int = 92) -> str:
    """Save a JPEG copy of the KR card next to the PNG (for the Instagram API).

    Instagram Content Publishing is most reliable with JPEG. The PNG remains the
    canonical card_image for Threads (never replaced); this just adds {stem}.jpg
    in the same folder and returns its repo-relative path.
    """
    from PIL import Image

    jpg_path = png_path.with_suffix(".jpg")
    with Image.open(png_path) as im:
        im.convert("RGB").save(jpg_path, "JPEG", quality=quality, optimize=True)
    try:
        rel = jpg_path.relative_to(BASE_DIR).as_posix()
    except ValueError:
        rel = jpg_path.name
    print(f"[corebrief] saved JPEG copy {rel}")
    return rel


# ---------------------------------------------------------------------------
# Build one language card + bundle section
# ---------------------------------------------------------------------------
def build_side(
    lang: str,
    item: Item,
    paragraphs: list[str],
    now_kst: dt.datetime,
    run_id: str,
    use_gemini: bool,
) -> dict:
    pub_kst = item.published.astimezone(KST)
    source_name = item.source or ("연합뉴스" if lang == "kr" else "News")
    headline = clean_title(item.title, source_name)
    if not headline:
        headline = item.title

    facts = build_plain_facts(item, source_name, headline, paragraphs, pub_kst)
    body_text = " ".join([item.description] + paragraphs[:2])
    category = infer_category(headline, body_text, lang)
    ai_polished = False

    if use_gemini:
        polished = gemini_polish(item, headline, facts, paragraphs)
        if polished:
            ai_headline = polished["headline"].strip()
            ai_cat = polished.get("category", "").strip()
            if ai_headline:
                headline = ai_headline
            if ai_cat and len(ai_cat) <= 16:
                category = ai_cat
            facts = polished["facts"]
            ai_polished = True

    # Ensure exactly 3 bullets
    if len(facts) < 3:
        facts = facts + [facts[-1] if facts else ""] * (3 - len(facts))
    facts = facts[:3]

    card_rel = f"output/{run_id}-{'kr' if lang == 'kr' else 'gl'}.png"
    if lang == "kr":
        cfg = kr_card_cfg(headline, facts, category, source_name, pub_kst, now_kst)
        caption = build_threads_caption(headline, facts, now_kst)
        reply = build_threads_reply(item, source_name, pub_kst)
        platform, account, publish_key = "threads", "@corebrief_kr", "threads"
    else:
        cfg = gl_card_cfg(headline, facts, category, source_name, pub_kst, now_kst)
        caption = build_x_caption(headline, facts)
        reply = build_x_reply(item, source_name, pub_kst)
        platform, account, publish_key = "x", "@CoreBrief_gl", "x"

    render_card.render_card(cfg, BASE_DIR / card_rel)

    # KR cards also get a JPEG copy for Instagram (PNG stays canonical for Threads)
    card_jpg_rel = save_kr_card_jpeg(BASE_DIR / card_rel) if lang == "kr" else None

    section = {
        "platform": platform,
        "account": account,
        "theme": card_rel.split("-")[-1].replace(".png", ""),
        "language": "ko" if lang == "kr" else "en",
        "category": category,
        "headline": headline,
        "facts": facts,
        "source_name": source_name,
        "article_title": item.title,
        "article_url": item.link,
        "guid": item.guid,
        "published_at": item.published.isoformat(),
        "published_at_kst": pub_kst.isoformat(),
        "card_image": card_rel,
        "card_config": cfg,
        "caption": caption,
        "reply": reply,
        "subscribe_url": SUBSCRIBE_KR if lang == "kr" else SUBSCRIBE_GL,
        "dedup_keys": item_keys(item),
        "ai_polished": ai_polished,
        "score": round(item.score, 2),
        "publish": {publish_key: {"state": "pending"}},
    }
    if card_jpg_rel:
        section["card_image_jpg"] = card_jpg_rel
    return section


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="CoreBrief RSS → card PNG + bundle builder")
    ap.add_argument("--dry-run", action="store_true",
                    help="state/posted.json 을 변경하지 않고 카드·번들만 생성")
    ap.add_argument("--no-article", action="store_true",
                    help="기사 원문 본문 발췌(베스트 에포트)를 건너뜀")
    ap.add_argument("--no-gemini", action="store_true",
                    help="GEMINI_API_KEY 가 있어도 AI 정리를 건너뜀")
    args = ap.parse_args()

    now_utc = dt.datetime.now(UTC)
    now_kst = now_utc.astimezone(KST)
    run_id = now_kst.strftime("%Y%m%d-%H%M")
    print(f"[corebrief] run_id={run_id} ({now_kst:%Y-%m-%d %H:%M} KST) dry_run={args.dry_run}")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()
    posted_keys = posted_key_set(state)

    # ---- Fetch feeds (primary, then fallback if needed) ----
    kr_items, kr_errors = fetch_lang_items(KR_FEEDS, now_utc)
    kr_items = dedupe_items(kr_items)
    print(f"[corebrief] KR primary feeds: {len(kr_items)} items, {len(kr_errors)} feed errors")
    for e in kr_errors:
        print(f"[corebrief]   KR feed error: {e}")

    gl_items, gl_errors = fetch_lang_items(GL_FEEDS, now_utc)
    gl_items = dedupe_items(gl_items)
    print(f"[corebrief] GL primary feeds: {len(gl_items)} items, {len(gl_errors)} feed errors")
    for e in gl_errors:
        print(f"[corebrief]   GL feed error: {e}")

    kr_item = select_item(kr_items, now_utc, posted_keys)
    if kr_item is None:
        fb_items, fb_errors = fetch_lang_items(KR_FALLBACK_FEEDS, now_utc)
        fb_items = dedupe_items(fb_items)
        print(f"[corebrief] KR fallback feeds: {len(fb_items)} items, {len(fb_errors)} errors")
        kr_item = select_item(fb_items, now_utc, posted_keys)

    gl_item = select_item(gl_items, now_utc, posted_keys)
    if gl_item is None:
        fb_items, fb_errors = fetch_lang_items(GL_FALLBACK_FEEDS, now_utc)
        fb_items = dedupe_items(fb_items)
        print(f"[corebrief] GL fallback feeds: {len(fb_items)} items, {len(fb_errors)} errors")
        gl_item = select_item(fb_items, now_utc, posted_keys)

    if gl_item is not None and kr_item is not None:
        # avoid the exact same article on both cards
        if set(item_keys(gl_item)) & set(item_keys(kr_item)):
            gl_item = select_item(gl_items, now_utc, posted_keys, set(item_keys(kr_item)))

    if kr_item is None and gl_item is None:
        print("[corebrief] no fresh unposted items found — nothing to build")
        return 0

    # ---- Article enrichment (best effort) ----
    kr_paras = [] if (kr_item is None or args.no_article) else fetch_article_text(kr_item)
    gl_paras = [] if (gl_item is None or args.no_article) else fetch_article_text(gl_item)
    if kr_item is not None:
        print(f"[corebrief] KR selected: {kr_item.source} | {clean_title(kr_item.title, kr_item.source)} | "
              f"{kr_item.link} | score={kr_item.score:.1f} | paras={len(kr_paras)}")
    if gl_item is not None:
        print(f"[corebrief] GL selected: {gl_item.source} | {clean_title(gl_item.title, gl_item.source)} | "
              f"{gl_item.link} | score={gl_item.score:.1f} | paras={len(gl_paras)}")

    use_gemini = (not args.no_gemini) and bool(os.environ.get("GEMINI_API_KEY", "").strip())
    if not use_gemini and not args.no_gemini:
        print("[corebrief] Gemini polish: skipped (GEMINI_API_KEY not set)")

    bundle: dict = {
        "version": 1,
        "run_id": run_id,
        "generated_at": now_utc.isoformat(),
        "generated_at_kst": now_kst.isoformat(),
        "dry_run": bool(args.dry_run),
    }

    if kr_item is not None:
        bundle["kr"] = build_side("kr", kr_item, kr_paras, now_kst, run_id, use_gemini)
    if gl_item is not None:
        bundle["gl"] = build_side("gl", gl_item, gl_paras, now_kst, run_id, use_gemini)

    bundle_name = f"{run_id}-bundle.json"
    bundle_rel = f"output/{bundle_name}"
    bundle_path = OUTPUT_DIR / bundle_name
    bundle_path.write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[corebrief] wrote {bundle_rel}")

    # latest pointer for publish_social.py
    latest = {
        "run_id": run_id,
        "bundle": bundle_rel,
        "generated_at": now_utc.isoformat(),
        "dry_run": bool(args.dry_run),
    }
    (OUTPUT_DIR / "latest.json").write_text(json.dumps(latest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    removed = prune_old_outputs()
    if removed:
        print(f"[corebrief] pruned {len(removed)} old output files")

    # ---- Update state (never in dry-run) ----
    if args.dry_run:
        print("[corebrief] dry-run: state/posted.json NOT modified")
    else:
        posted = state.setdefault("posted", [])
        entries_added = 0
        for lang_key in ("kr", "gl"):
            sec = bundle.get(lang_key)
            if not sec:
                continue
            posted.append({
                "run_id": run_id,
                "platform": lang_key,
                "source": sec["source_name"],
                "title": sec["article_title"],
                "headline": sec["headline"],
                "url": sec["article_url"],
                "keys": sec["dedup_keys"],
                "selected_at": now_utc.isoformat(),
                "bundle": bundle_rel,
            })
            entries_added += 1
        if len(posted) > MAX_STATE_ENTRIES:
            del posted[: len(posted) - MAX_STATE_ENTRIES]
        state["version"] = 1
        state["updated_at"] = now_utc.isoformat()
        state["last_run"] = {
            "run_id": run_id,
            "generated_at": now_utc.isoformat(),
            "bundle": bundle_rel,
            "kr_url": bundle.get("kr", {}).get("article_url"),
            "gl_url": bundle.get("gl", {}).get("article_url"),
        }
        save_state(state)
        print(f"[corebrief] state/posted.json updated: +{entries_added} entries (total {len(posted)})")

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
