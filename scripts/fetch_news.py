#!/usr/bin/env python3
"""Collect recent, relevant industry news from Google News RSS.

Google News is used only as a discovery feed. Its timestamp is preserved as
``rss_published_at``; publisher evidence supplies ``published_at`` and ``date``.
Only publisher-verified news may enter the daily digest.
"""

from __future__ import annotations

import argparse
import base64
import calendar
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import html
import io
import json
import os
import re
import sys
import unicodedata
from difflib import SequenceMatcher
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Iterable
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from news_dates import article_url, publication_evidence, verified_news
from source_catalog import LOCALES, EQUIPMENT_COMPANIES, CONGLOMERATES, equipment_section, company_matches, expanded_queries, robot_scope_exclusion

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:  # URL enrichment is optional in unit tests.
    requests = None
    BeautifulSoup = None

try:
    import feedparser
except ImportError:  # Unit tests can inject a parser without this dependency.
    feedparser = None


JST = timezone(timedelta(hours=9))
MAX_AGE_DAYS = int(os.getenv("NEWS_MAX_AGE_DAYS", "7"))
SPECIALTY_MAX_AGE_DAYS = int(os.getenv("SPECIALTY_MAX_AGE_DAYS", "60"))
ACADEMIC_MAX_AGE_DAYS = int(os.getenv("ACADEMIC_MAX_AGE_DAYS", "90"))
PATENT_MAX_AGE_DAYS = int(os.getenv("PATENT_MAX_AGE_DAYS", "365"))
MAX_ITEMS_PER_QUERY = int(os.getenv("NEWS_MAX_ITEMS_PER_QUERY", "60"))
MAX_ENRICH_ARTICLES = int(os.getenv("NEWS_MAX_ENRICH_ARTICLES", "240"))
MAX_PATENTS_TOTAL = int(os.getenv("MAX_PATENTS_TOTAL", "30"))
HTTP_TIMEOUT_SECONDS = int(os.getenv("NEWS_HTTP_TIMEOUT_SECONDS", "15"))
EXTRACTION_VERSION = 3

# Discovery is broad and multilingual; publication filtering happens later. The
# ``when:Nd`` clause is appended in build_feed_url(), so Google is asked for
# recent results before our own strict timestamp check runs.
SEARCH_QUERIES_GENERAL = [
    '"ユニ・チャーム" (おむつ OR 生理用品 OR 衛生用品 OR 新製品 OR 決算 OR 投資)',
    '"花王" (おむつ OR 生理用品 OR 衛生用品 OR 家庭紙 OR 研究開発)',
    '("P&G Japan" OR "Kimberly-Clark" OR Essity) (diaper OR tissue OR hygiene OR おむつ)',
    '(大王製紙 OR 王子ホールディングス OR 日本製紙) (家庭紙 OR パルプ OR 衛生用品 OR 投資)',
    '(Vinda OR Hengan OR 中顺洁柔 OR 维达 OR 恒安) (ティシュー OR おむつ OR 衛生用品)',
    '(家庭紙 OR トイレットペーパー OR ティシュー) (価格 OR 値上げ OR 規制 OR 市場)',
    '(おむつ OR 生理用品 OR ナプキン) (新製品 OR 素材 OR 技術 OR リサイクル)',
    '(衛生用品 OR 紙おむつ OR 生理用品) (企業 OR 工場 OR 生産 OR 発売 OR 技術)',
    '(家庭紙 OR 衛生用紙 OR ティッシュ) (メーカー OR 工場 OR 生産 OR 価格)',
    '(紙パルプ OR 古紙 OR セルロース) (価格 OR 技術 OR 投資 OR 生産)',
    '(吸水性樹脂 OR SAP OR エアレイド OR 不織布) (衛生用品 OR おむつ OR 生理用品)',
    '(介護用おむつ OR 大人用おむつ OR 失禁用品) (新製品 OR 市場 OR 技術)',
    '(生理用品 OR フェムケア OR 月経) (素材 OR 新製品 OR 企業 OR 技術)',
    '(tissue OR toilet paper OR diaper OR hygiene) (Japan OR Asia) (launch OR investment OR plant OR technology)',
]

SEARCH_QUERIES_SPECIALTY = [
    '(不織布 OR 吸収体 OR パルプ) (新技術 OR 原料価格 OR 生産設備 OR サステナビリティ)',
    '(ウェットティッシュ OR ウエットティッシュ OR ウェットワイプ OR "wet tissue" OR "wet wipe") (新製品 OR 市場 OR 技術)',
]

SEARCH_QUERIES_MACHINE = [
    '(瑞光 OR Zuiko OR GDM OR Fameccanica) (おむつ OR ナプキン OR 吸収体) (加工機 OR 製造設備)',
    '(OPTIMA OR FANUC OR ファナック) (衛生用品 OR 不織布) (包装機 OR パレタイザー OR 自動化)',
    '(衛生用品 OR おむつ OR ナプキン) (製造機械 OR 包装ライン OR パレタイザー)',
    '("diaper machine" OR "sanitary napkin machine" OR "absorbent hygiene") (Fameccanica OR GDM OR Zuiko)',
    '("case packer" OR palletizer OR "packaging automation") (tissue OR diaper OR hygiene)',
]

ACADEMIC_QUERIES = [
    'site:jstage.jst.go.jp (家庭紙 OR 衛生用品 OR 不織布 OR 吸収体)',
]

# Legacy payload parser for archived imports. Live discovery uses company_patents.
PATENT_SEARCH_QUERY = (
    '("absorbent article" OR "disposable diaper" OR "sanitary napkin" OR '
    '"tissue paper" OR "wet wipe" OR "absorbent sheet" OR "diaper manufacturing")'
)

SEARCH_QUERIES = SEARCH_QUERIES_GENERAL + SEARCH_QUERIES_SPECIALTY + SEARCH_QUERIES_MACHINE

CATEGORY_NAMES = {
    "①": "日用品・衛生用品メーカー",
    "②": "製紙・パルプメーカー",
    "③": "不織布・吸収体加工機メーカー",
    "④": "包装機・パレタイジング設備メーカー",
    "⑤": "ウェットティッシュ製造メーカー",
    "⑥": "ティッシュペーパー・家庭紙専業メーカー",
    "⑦": "学術論文・特許情報",
}

KNOWN_COMPANIES = [
    "ユニ・チャーム", "花王", "P&G Japan", "P&G", "ライオン",
    "Kimberly-Clark", "キンバリー・クラーク", "Essity", "大王製紙",
    "王子ホールディングス", "王子製紙", "日本製紙", "瑞光", "Zuiko",
    "GDM", "Fameccanica", "OPTIMA", "ファナック", "FANUC", "Vinda",
    "维达", "Hengan", "恒安", "中顺洁柔", "Winner Medical", "稳健医疗",
    "住友精化", "G-Place", "日本製紙クレシア", "丸富製紙", "カミ商事",
    'Babycare', 'Tork', '北越パレット', 'アイオイ・システム', 'グンゼ',
    '王子ネピア', 'リブドゥコーポレーション', 'レック', '日本触媒',
]

CORE_TERMS = [
    "家庭紙", "ティシュー", "ティッシュ", "トイレットペーパー", "衛生用紙",
    "ペーパータオル", "キッチンペーパー", "おむつ", "オムツ", "ナプキン",
    "生理用品", "月経", "ロリエ", "失禁", "ウェットティッシュ", "ウエットティッシュ", "ウェットティシュー", "ウエットティシュー", "ウェットワイプ", "ウエットワイプ", "不織布",
    "吸収体", "パルプ", "衛生用品", "diaper", "tissue", "hygiene",
    "ティシュ", "おしりふき", "吸水ケア", "尿とりパッド", "紙パンツ", "ポイズ", "アテント",
    "スコッティ", "クリネックス", "エルモア",
    "sanitary napkin", "nonwoven", "absorbent core", "wet tissue", "wet wipe",
    '纸尿裤', '卫生巾', '生活用纸', '纸巾', '湿巾', '无纺布', '吸水树脂',
]

MACHINE_TERMS = [
    "加工機", "包装機", "パレタイザー", "製造設備", "製造機械", "包装ライン",
    "充填機", "自動化", "machinery", "packaging machine",
]

PATENT_DOMAIN_TERMS = CORE_TERMS + MACHINE_TERMS + [
    "吸水性樹脂", "高吸水性", "セルロース", "エアレイド", "紙製品", "抄紙",
    "absorbent article", "absorbent sheet", "superabsorbent", "incontinence",
    "menstrual", "paper product", "papermaking", "cellulose", "airlaid",
]

OFFTOPIC_TERMS = [
    "洗濯洗剤", "柔軟剤", "シャンプー", "コンディショナー", "ボディソープ",
    "化粧品", "ファンデーション", "ハミガキ", "歯磨き", "歯ブラシ", "口腔",
    "ペットフード", "ドッグフード", "キャットフード", "コーヒー", "ビール", "サプリメント",
]

MARKET_REPORT_SPAM_TERMS = [
    "市場調査レポートを発表", "市場調査レポート販売", "世界市場予測",
    "市場規模、シェア、成長", "調査レポートの販売を開始", "2030年までの予測",
    "2031年までの予測", "2032年までの予測", "2033年までの予測",
    "おすすめ人気ランキング", "徹底比較", "口コミ・評判",
]

LOW_TRUST_SOURCES = [
    "Fortune Business Insights", "Report Ocean", "Research Nester",
    "Global Information", "Dream News", "NEWSCAST", "newscast.jp",
    "ドリームニュース", "Spherical Insights", "ねとらぼ", "ウォーカープラス",
    "LIMO", "au Webポータル", "news.nicovideo.jp", "ニコニコニュース",
    "ニュースメディアVOIX",
]

CLICKBAIT_TERMS = [
    "作者に聞く", "おすすめ人気", "口コミ", "ライフスタイル", "収納ボックス",
    "トイレットペーパーケース", "ティッシュケース", "無印アイテム", "かわいすぎる", "わんちゃん",
    "絵本が発売", "1歳の日常",
    "前場コメント", "後場コメント", "クロワッサン化", "芯に重ねて",
]

HIGH_TRUST_SOURCES = [
    "日本経済新聞", "Reuters", "ロイター", "Bloomberg", "NHK", "共同通信",
    "時事通信", "日刊工業新聞", "化学工業日報", "日本食糧新聞",
]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def isoformat_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def strip_html(value: str | None) -> str:
    text = re.sub(r"<[^>]+>", " ", value or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def normalize_text(value: str | None) -> str:
    text = unicodedata.normalize("NFKC", value or "").lower()
    return re.sub(r"[\W_]+", "", text, flags=re.UNICODE)


def title_without_source(title: str, source_name: str = "") -> str:
    cleaned = strip_html(title)
    if source_name:
        cleaned = re.sub(rf"\s+(?:-\s*)?{re.escape(source_name)}\s*$", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def canonicalize_url(url: str) -> str:
    if not url:
        return ""
    parts = urlsplit(url.strip())
    keep = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if not k.lower().startswith("utm_") and k.lower() not in {"fbclid", "gclid"}]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, urlencode(keep), ""))


def parse_published_at(entry: Any) -> datetime | None:
    """Return a timezone-aware UTC timestamp from a feed entry."""
    for key in ("published_parsed",):
        parsed = entry.get(key)
        if parsed:
            try:
                return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)
            except (TypeError, ValueError, OverflowError):
                pass
    for key in ("published",):
        raw = entry.get(key)
        if not raw:
            continue
        try:
            parsed = parsedate_to_datetime(raw)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except (TypeError, ValueError, OverflowError):
            pass
    return None


def extract_source(entry: Any) -> tuple[str, str]:
    source = entry.get("source") or {}
    if isinstance(source, dict):
        name = strip_html(source.get("title") or source.get("value") or "")
        url = source.get("href") or source.get("url") or ""
        return name, canonicalize_url(url)
    return strip_html(str(source)), ""


def extract_company(text: str) -> str:
    normalized = normalize_text(text)
    for company in EQUIPMENT_COMPANIES:
        if company_matches(company, text):
            return company
    for company in KNOWN_COMPANIES:
        if normalize_text(company) in normalized:
            return company
    return "不明"


def determine_info_type(text: str) -> str:
    lowered = unicodedata.normalize("NFKC", text).lower()
    checks = [
        ("特許", ["特許", "patent"]),
        ("研究開発", ["研究", "論文", "学会", "技術開発", "research", "development"]),
        ("包装機技術", ["包装機", "包装ライン", "packaging machine", "パレタイザー"]),
        ("加工機技術", ["加工機", "製造機械", "製造設備", "machinery"]),
        ("新製品", ["新製品", "新商品", "新発売", "launch", "リニューアル"]),
        ("投資", ["投資", "買収", "出資", "m&a", "決算", "業績"]),
        ("環境", ["環境", "サステナ", "リサイクル", "carbon", "eco"]),
        ("規制", ["規制", "法律", "regulation", "値上げ", "価格改定"]),
    ]
    for label, terms in checks:
        if any(term in lowered for term in terms):
            return label
    return "其他"


def map_category(text: str, *, academic: bool = False) -> tuple[str, str]:
    lowered = unicodedata.normalize("NFKC", text).lower()
    equipment = equipment_section(text)
    if academic or 'j-stage' in lowered:
        category = "⑦"
    elif equipment:
        category = '③' if equipment == 'machine' else '④'
    elif any(term.lower() in lowered for term in ("包装機", "パレタイザー", "包装ライン", "optima", "fanuc", "ファナック")):
        category = "④"
    elif any(term.lower() in lowered for term in ("加工機", "製造機械", "製造設備", "瑞光", "zuiko", "fameccanica", "gdm")):
        category = "③"
    elif any(term in lowered for term in (
        "ウェットティッシュ", "ウエットティッシュ",
        "ウェットティシュ", "ウエットティシュ",
        "ウェットティシュー", "ウエットティシュー",
        "ウェットワイプ", "ウエットワイプ",
        "ウェットシート", "ウエットシート", "おしりふき",
        "wet tissue", "wet tissues", "wet wipe", "wet wipes",
    )):
        category = "⑤"
    elif any(term in lowered for term in ("パルプ", "製紙", "王子ホールディングス", "日本製紙", "大王製紙")):
        category = "②"
    elif any(term in lowered for term in ("トイレットペーパー", "ティシュ", "ティッシュ", "家庭紙", "ペーパーふきん", "ハンドタオル")):
        category = "⑥"
    else:
        category = "①"
    return category, CATEGORY_NAMES[category]


def assess_relevance(title: str, snippet: str, source_name: str = "", *, academic: bool = False) -> tuple[bool, list[str]]:
    robot_reason = robot_scope_exclusion(title, snippet)
    if robot_reason:
        return False, [robot_reason]
    if re.search(r'オートメーション新聞\s*No\.|今週のニュースまとめ|weekly news roundup', title, re.I):
        return False, ['newsletter_index_not_single_event']
    text = f"{title} {snippet}"
    lowered = unicodedata.normalize("NFKC", text).lower()
    flags: list[str] = []
    subject = unicodedata.normalize('NFKC', title).lower()
    if any(term in subject for term in (
            '行方不明', '侵入し', '停職処分', '逮捕', 'フィギュア', '漫画', 'マンガ',
            '株主優待', '銘柄', 'シェフ', 'アティッシュ', 'たかいたかい', 'ちょい拭き',
            '卓上で使えるケース', '育児体験')):
        return False, ['incidental_keyword_not_industry_news']
    if any(term in subject for term in (
            'ロボットサッカー', 'robot soccer', '掃除機', '清掃ロボット', 'ごみ箱ロボット',
            'surgical robot', 'robot vacuum', 'welding', '溶接', 'metal 3d print',
            '霧ヶ峰', 'エアコン', '原子炉', 'nuclear', 'small modular reactor',
            'stock holds', 'is abb', 'sa mines', 'mining operat', '株価', '投資分野', '平均年収', '人気ランキング',
            'ティッシュ収納', '価格を解剖', '知事表彰')):
        return False, ['outside_supply_chain_scope']
    if any(term in subject for term in ('見逃し配信', '再配信', '市場動向セミナー', '助手ロボット', 'ロボット住宅',
                                       'lovot', 'aibo', 'アニマルウェア', '愛玩ロボット', 'ロボホン')):
        return False, ['not_a_manufacturer_or_production_technology_event']
    if re.search(r'建物さんぽ|ふるさと納税|絵画コンテスト|market to 20\d\d\b', subject):
        return False, ['consumer_or_market_noise']
    if (any(term in subject for term in ('薬局', '児童養護施設', '無償提供', '寄贈'))
            and extract_company(title) == '不明'
            and not ('段ボール' in subject and 'デジタル印刷' in snippet[:900])):
        return False, ['local_community_story_without_target_manufacturer']
    if any(term in subject for term in ('gpt-', 'chatgpt')) and not any(term in subject for term in ('導入', '製造', '工場', '制御')):
        return False, ['general_ai_not_production_application']
    if any(term in subject for term in ('market growth', 'market forecast', 'market size', 'market report',
                                       'market to reach', 'market is projected', 'market to hit')):
        return False, ['market_report_spam']
    if 'market' in subject and 'cagr' in lowered and any(term in lowered for term in ('forecast', 'projected', 'billion', 'sample report')):
        return False, ['market_report_spam']
    if any(term.lower() in lowered for term in MARKET_REPORT_SPAM_TERMS):
        return False, ["market_report_spam"]
    if "市場" in lowered and "レポート" in lowered:
        return False, ["market_report_spam"]
    if re.search(r"市場.{0,45}(?:20\d{2}年|cagr|収益構造).{0,30}(?:予測|見通し|成長|分析)", lowered):
        return False, ["market_report_spam"]
    if any(term.lower() in lowered for term in CLICKBAIT_TERMS):
        return False, ["consumer_or_market_noise"]
    has_core = any(term.lower() in lowered for term in CORE_TERMS)
    has_machine = bool(equipment_section(text)) or any(term.lower() in lowered for term in MACHINE_TERMS
        if term not in {'自動化', '製造設備', '製造機械'})
    has_company = extract_company(text) != "不明"
    has_offtopic = not equipment_section(title) and any(term.lower() in lowered for term in OFFTOPIC_TERMS)
    business_signals = (
        "決算", "業績", "投資", "買収", "出資", "m&a", "工場", "生産能力",
        "研究開発", "特許", "中期経営", "事業再編", "提携", "規制", "価格改定",
        'partnership', 'collaboration', 'investment', 'acquisition', 'earnings', '投产', '扩产', '合作',
    )
    has_business_signal = any(term in lowered for term in business_signals)
    if has_offtopic:
        return False, ["off_topic"]
    if academic:
        relevant = (has_core or has_company) and any(k in lowered for k in ("特許", "論文", "patent", "研究"))
    else:
        relevant = has_core or has_machine or (has_company and has_business_signal and extract_company(text) not in CONGLOMERATES)
        event_signals = business_signals + (
            '発売', '発表', '新商品', '新製品', '新登場', 'リニューアル', '開発', '導入', '稼働', '実証',
            'ラインナップ', '拡充', '値上げ', '寄贈', '寄付', '製造', '生産', '需要',
            'リサイクル', 'サステナ', '市場', '調査', '価格', 'launch', 'investment',
            'plant', 'technology', 'production', 'recycling', 'acquisition',
            '出展', '展示', '受賞', '展開', 'unveil', 'introduc', 'showcase', 'automation',
            'debuts', 'announc', 'introduc', '发布', '推出', '新品', '自动化', '展会',
        )
        # A diaper/tissue mentioned in an anecdote is not a manufacturer event.
        relevant = relevant and any(signal in lowered for signal in event_signals)
    if not relevant:
        return False, ["no_industry_signal"]
    low_trust = any(name.lower() in source_name.lower() for name in LOW_TRUST_SOURCES)
    if low_trust and ("市場" in lowered or not has_company):
        return False, ["low_trust_source"]
    if low_trust:
        flags.append("low_trust_source")
    return True, flags


def source_confidence(source_name: str, source_url: str, flags: Iterable[str]) -> str:
    if "low_trust_source" in flags:
        return "低"
    host = urlsplit(source_url).netloc.lower()
    if any(name.lower() in source_name.lower() for name in HIGH_TRUST_SOURCES):
        return "高"
    if any(domain in host for domain in (
        "unicharm.co.jp", "kao.com", "daio-paper.co.jp", "ojiholdings.co.jp",
        "nipponpapergroup.com", "zuiko.co.jp", "essity.com", "kimberly-clark.com",
        "jstage.jst.go.jp", "patents.google.com",
    )):
        return "高"
    return "中"


def article_fingerprint(item: dict[str, Any]) -> str:
    if item.get('patent_number'):
        return 'patent:' + item['patent_number']
    title = title_without_source(item.get("title", ""), item.get("source_name", ""))
    raw = "|".join((normalize_text(title), normalize_text(item.get("source_name", "")), item.get("date", "")))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def build_feed_url(query: str, max_age_days: int, language: str = 'ja') -> str:
    dated_query = query if re.search(r"\bwhen:\d+[dhm]\b", query) else f"{query} when:{max_age_days}d"
    locale = LOCALES[language]
    return f"https://news.google.com/rss/search?q={quote(dated_query)}&hl={locale['hl']}&gl={locale['gl']}&ceid={locale['ceid']}"


def _patent_is_relevant(title: str, abstract: str) -> bool:
    text = unicodedata.normalize("NFKC", f"{title} {abstract}").lower()
    has_domain_term = any(term.lower() in text for term in PATENT_DOMAIN_TERMS)
    animal_only = any(term in text for term in ("animal litter", "animal toilet", "pet food", "猫砂", "ペットフード"))
    has_human_hygiene = any(term in text for term in (
        "diaper", "sanitary", "menstrual", "incontinence", "おむつ", "生理", "ナプキン", "失禁",
    ))
    return has_domain_term and (not animal_only or has_human_hygiene)


def parse_google_patents_html(
    page_html: str,
    *,
    company: str,
    now: datetime | None = None,
    max_age_days: int = PATENT_MAX_AGE_DAYS,
    max_results: int = MAX_PATENTS_TOTAL,
) -> list[dict[str, Any]]:
    """Parse visible Google Patents search-result cards into report records."""
    if BeautifulSoup is None:
        raise RuntimeError("beautifulsoup4 is required for direct patent collection")
    reference_time = (now or utc_now()).astimezone(timezone.utc)
    cutoff_date = reference_time.date() - timedelta(days=max_age_days)
    soup = BeautifulSoup(page_html, "html.parser")
    results: list[dict[str, Any]] = []

    for article in soup.select("article.result"):
        result_link = article.select_one("state-modifier[data-result]")
        result_path = result_link.get("data-result", "") if result_link else ""
        path_match = re.search(r"patent/([^/]+)/([a-z]{2})", result_path)
        if not path_match:
            continue
        publication_number, language = path_match.groups()

        title_node = article.select_one("h3")
        title = strip_html(title_node.get_text(" ", strip=True) if title_node else "")
        dates_node = article.select_one("h4.dates")
        dates_text = strip_html(dates_node.get_text(" ", strip=True) if dates_node else "")
        published_match = re.search(r"Published\s+(\d{4}-\d{2}-\d{2})", dates_text)
        if not title or not published_match:
            continue
        published_date = datetime.strptime(published_match.group(1), "%Y-%m-%d").date()
        if published_date < cutoff_date or published_date > reference_time.date() + timedelta(days=1):
            continue

        abstract_nodes = article.select("div.abstract raw-html")
        abstract = strip_html(abstract_nodes[-1].get_text(" ", strip=True)) if abstract_nodes else ""
        if not _patent_is_relevant(title, abstract):
            continue

        patent_url = f"https://patents.google.com/patent/{publication_number}/{language}"
        published = datetime.combine(published_date, datetime.min.time(), tzinfo=timezone.utc)
        flags = ["direct_patent_source"]
        if len(abstract) < 60:
            abstract = title
            flags.append("title_only_summary")
            fulltext_status = "unavailable"
        else:
            fulltext_status = "excerpt_extracted"
        item = {
            "title": title,
            "summary": abstract[:1800],
            "company": company,
            "date": published_date.isoformat(),
            "published_at": isoformat_utc(published),
            "collected_at": isoformat_utc(reference_time),
            "category_id": "⑦",
            "category_name": CATEGORY_NAMES["⑦"],
            "info_type": "特許",
            "url": patent_url,
            "source_name": "Google Patents",
            "source_url": "https://patents.google.com/",
            "discovery_provider": "Google Patents direct",
            "discovery_query": company,
            "confidence": "高",
            "quality_flags": flags,
            "fulltext_status": fulltext_status,
            "patent_number": publication_number,
            "is_academic": True,
            "permanent_record": True,
        }
        item["fingerprint"] = article_fingerprint(item)
        results.append(item)
        if len(results) >= max_results:
            break
    return results


def parse_google_patents_payload(
    payload: dict[str, Any],
    *,
    company: str = "",
    now: datetime | None = None,
    max_age_days: int = PATENT_MAX_AGE_DAYS,
    max_results: int = MAX_PATENTS_TOTAL,
) -> list[dict[str, Any]]:
    """Parse the structured result used by the Google Patents search page."""
    reference_time = (now or utc_now()).astimezone(timezone.utc)
    cutoff_date = reference_time.date() - timedelta(days=max_age_days)
    clusters = payload.get("results", {}).get("cluster", [])
    rows = [row for cluster in clusters for row in cluster.get("result", [])]
    results: list[dict[str, Any]] = []

    for row in rows:
        patent = row.get("patent") or {}
        publication_number = strip_html(patent.get("publication_number") or "")
        # This report monitors Japanese publications. International family data
        # remains available on the linked patent detail page.
        if not publication_number.startswith("JP"):
            continue
        title = strip_html(patent.get("title") or "")
        abstract = strip_html(patent.get("snippet") or "")
        publication_date = patent.get("publication_date") or ""
        try:
            published_date = datetime.strptime(publication_date, "%Y-%m-%d").date()
        except (TypeError, ValueError):
            continue
        if published_date < cutoff_date or published_date > reference_time.date() + timedelta(days=1):
            continue
        if not _patent_is_relevant(title, abstract):
            continue

        language = patent.get("language") or "en"
        published = datetime.combine(published_date, datetime.min.time(), tzinfo=timezone.utc)
        flags = ["direct_patent_source"]
        if len(abstract) < 60:
            abstract = title
            flags.append("title_only_summary")
            fulltext_status = "unavailable"
        else:
            fulltext_status = "excerpt_extracted"
        raw_assignee = strip_html(patent.get("assignee") or "")
        detected_company = company or extract_company(raw_assignee)
        if detected_company == "不明" and raw_assignee:
            detected_company = raw_assignee[:80]
        item = {
            "title": title,
            "summary": abstract[:1800],
            "company": detected_company or "不明",
            "date": published_date.isoformat(),
            "published_at": isoformat_utc(published),
            "collected_at": isoformat_utc(reference_time),
            "category_id": "⑦",
            "category_name": CATEGORY_NAMES["⑦"],
            "info_type": "特許",
            "url": f"https://patents.google.com/patent/{publication_number}/{language}",
            "source_name": "Google Patents",
            "source_url": "https://patents.google.com/",
            "discovery_provider": "Google Patents direct",
            "discovery_query": PATENT_SEARCH_QUERY,
            "confidence": "高",
            "quality_flags": flags,
            "fulltext_status": fulltext_status,
            "patent_number": publication_number,
            "is_academic": True,
            "permanent_record": True,
        }
        item["fingerprint"] = article_fingerprint(item)
        results.append(item)
        if len(results) >= max_results:
            break
    return results


def fetch_google_patents(*, now=None, existing=(), diagnostics=None,
                         max_results=MAX_PATENTS_TOTAL, session=None):
    """Return only current corporate disclosures with cross-checked detail pages."""
    from company_patents import collect
    rows, report = collect(now=now or utc_now(), existing=existing, limit=max_results, session=session)
    if diagnostics is not None:
        diagnostics['patent_review'] = report
    return rows


def _legacy_google_news_decode(article_id: str) -> str | None:
    """Decode old Google News IDs that directly contain the source URL."""
    try:
        raw = base64.urlsafe_b64decode(article_id + "=" * (-len(article_id) % 4))
    except (ValueError, TypeError):
        return None
    if raw.startswith(b"\x08\x13\x22"):
        raw = raw[3:]
    if raw.endswith(b"\xd2\x01\x00"):
        raw = raw[:-3]
    if not raw:
        return None
    length = raw[0]
    offset = 1
    if length >= 0x80 and len(raw) > 1:
        length = (length & 0x7F) | (raw[1] << 7)
        offset = 2
    candidate = raw[offset:offset + length].decode("utf-8", errors="ignore")
    return candidate if candidate.startswith(("http://", "https://")) else None


def _find_external_url(value: Any) -> str | None:
    if isinstance(value, str):
        if value.startswith(("http://", "https://")) and "news.google.com" not in value:
            return value.replace("\\u003d", "=").replace("\\u0026", "&")
        try:
            decoded = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return None
        return _find_external_url(decoded)
    if isinstance(value, list):
        for part in value:
            found = _find_external_url(part)
            if found:
                return found
    if isinstance(value, dict):
        for part in value.values():
            found = _find_external_url(part)
            if found:
                return found
    return None


def resolve_google_news_url(url: str, *, session: Any = None) -> str:
    """Best-effort resolution of a Google News RSS URL to the publisher URL.

    Google does not document this redirect protocol, so resolution failure is
    non-fatal and the original discovery URL remains usable in a browser.
    """
    parts = urlsplit(url)
    if not parts.netloc.endswith("news.google.com") or "/articles/" not in parts.path:
        return canonicalize_url(url)
    article_id = parts.path.rsplit("/", 1)[-1]
    legacy = _legacy_google_news_decode(article_id)
    if legacy:
        return canonicalize_url(legacy)
    if requests is None:
        return canonicalize_url(url)

    client = session or requests.Session()
    headers = {"User-Agent": "Mozilla/5.0 (compatible; industry-report/2.0)", "Accept-Language": "ja,en;q=0.8"}
    try:
        page = client.get(url, headers=headers, timeout=HTTP_TIMEOUT_SECONDS)
        page.raise_for_status()
        timestamp_match = re.search(r'data-n-a-ts="([^"]+)"', page.text)
        signature_match = re.search(r'data-n-a-sg="([^"]+)"', page.text)
        if not timestamp_match or not signature_match:
            return canonicalize_url(url)
        timestamp = int(timestamp_match.group(1))
        signature = signature_match.group(1)
        request_data = [
            "garturlreq",
            [["X", "X", ["X", "X"], None, None, 1, 1, "JP:ja", None, 1, None, None, None, None, None, 0, 1],
             "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0],
            article_id,
            timestamp,
            signature,
        ]
        rpc = [[[
            "Fbv4je", json.dumps(request_data, ensure_ascii=False, separators=(",", ":")), None, "1"
        ]]]
        response = client.post(
            "https://news.google.com/_/DotsSplashUi/data/batchexecute",
            params={"rpcids": "Fbv4je"},
            headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8", "Referer": "https://news.google.com/"},
            data={"f.req": json.dumps(rpc, ensure_ascii=False, separators=(",", ":"))},
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        for line in response.text.splitlines():
            if not line.startswith("["):
                continue
            try:
                decoded = json.loads(line)
            except json.JSONDecodeError:
                continue
            resolved = _find_external_url(decoded)
            if resolved:
                return canonicalize_url(resolved)
    except Exception:
        pass
    return canonicalize_url(url)


def fetch_article_details(url: str, *, session: Any = None, follow_original: bool = True) -> dict:
    """Extract publisher publication evidence alongside the article excerpt."""
    if requests is None or BeautifulSoup is None or not url or "news.google.com" in urlsplit(url).netloc:
        return {}
    client = session or requests.Session()
    try:
        response = client.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; industry-report/2.0)", "Accept-Language": "ja,en;q=0.8"},
            timeout=HTTP_TIMEOUT_SECONDS,
            allow_redirects=True,
        )
        response.raise_for_status()
        if 'application/pdf' in response.headers.get('Content-Type', '').lower() or urlsplit(response.url).path.lower().endswith('.pdf'):
            # The official index supplies publication evidence. PDF creation /
            # modification metadata is deliberately never used as a news date.
            if len(response.content) > 8_000_000:
                return {}
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(response.content))
            body = ' '.join((page.extract_text() or '') for page in reader.pages[:4])
            return {'excerpt': re.sub(r'\s+', ' ', body).strip()[:2400], 'excerpt_format': 'pdf'}
        if "html" not in response.headers.get("Content-Type", "").lower():
            return {}
        if len(response.content) > 3_000_000:
            return {}
        # A number of Japanese corporate sites omit charset or are incorrectly
        # interpreted as ISO-8859-1 by requests. Prefer detected encoding in
        # those cases to avoid storing mojibake in the dashboard.
        if not response.encoding or response.encoding.lower() in {"iso-8859-1", "latin-1"}:
            response.encoding = response.apparent_encoding or "utf-8"
        soup = BeautifulSoup(response.text, "html.parser")
        details = publication_evidence(soup, response.url)
        candidates = []
        for attrs in (
            {"property": "og:description"}, {"name": "description"},
            {"name": "twitter:description"},
        ):
            tag = soup.find("meta", attrs=attrs)
            if tag and tag.get("content"):
                candidates.append(strip_html(tag.get("content")))
        for unwanted in soup(["script", "style", "nav", "footer", "aside", "form", "noscript"]):
            unwanted.decompose()
        preferred = None
        if urlsplit(response.url).hostname == 'www.ishida.com':
            preferred = soup.select_one('main.rt_bn_news_detail')
        elif urlsplit(response.url).hostname == 'www.rengo.co.jp':
            preferred = soup.select_one('main#main')
        elif urlsplit(response.url).hostname == 'www.valmet.com':
            preferred = soup.select_one('.l-s-main__content .wysiwyg')
        elif urlsplit(response.url).hostname == 'www.sumibe.co.jp':
            preferred = soup.select_one('#mainArea, main, #contents, .contents')
        elif urlsplit(response.url).hostname == 'www.zuiko.co.jp':
            preferred = soup.select_one('.news_body')
        elif urlsplit(response.url).hostname == 'www.daio-paper.co.jp':
            preferred = soup.select_one('#article .post_content')
        elif urlsplit(response.url).hostname == 'www.fujikikai-inc.co.jp':
            preferred = soup.select_one('.area-cmn-article')
        elif urlsplit(response.url).hostname == 'www.aandd.co.jp':
            # The page h1 is the corporate logo; generic meta descriptions list
            # blood-pressure meters, unrelated to the packaging inspection news.
            heading = next((h for h in soup.select('h4.boxTit') if '主な出展製品' in h.get_text()), None)
            if heading:
                preferred = heading.parent
        elif urlsplit(response.url).hostname == 'www.automation-news.jp':
            preferred = soup.select_one('article .post_content')
            # This trade paper explicitly embeds the manufacturer's source
            # release in the article. Follow it once, not sidebar suggestions.
            if follow_original and preferred:
                links = preferred.select('a[href]')
                trusted = {'www.yaskawa.co.jp', 'www.omori.co.jp', 'www.fanuc.co.jp',
                           'www.unicharm.co.jp', 'www.daio-paper.co.jp', 'prtimes.jp'}
                links = [a for a in links if urlsplit(a['href']).hostname in trusted and
                         re.search(r'/(news|newsrelease|main/html/rd)/', urlsplit(a['href']).path)]
                for link in links[:3]:
                    if urlsplit(link['href']).hostname in trusted:
                        original = fetch_article_details(link['href'], session=session, follow_original=False)
                        if original.get('publication_date_status') == 'verified':
                            details['reporting_publication_evidence'] = details.copy()
                            details['original_source_url'] = link['href']
                            if original['publisher_date'] < details.get('publisher_date', '9999'):
                                details.update({k:v for k,v in original.items() if k != 'excerpt'})
        container = preferred or soup.select_one('[itemprop="articleBody"]') or soup.find("article") or soup.find("main")
        if container:
            paragraphs = [strip_html(node.get_text(" ", strip=True)) for node in container.find_all("p")]
            body = " ".join(part for part in paragraphs if len(part) >= 30)
            if body:
                if preferred:
                    candidates = [body[:1800]]
                else:
                    heading = soup.find('h1')
                    headline = normalize_text(heading.get_text()) if heading else ''
                    grams = {headline[i:i+3] for i in range(max(0, len(headline)-2))}
                    body_text = normalize_text(body)
                    overlap = sum(g in body_text for g in grams) / max(1, len(grams))
                    # Some portals' <main><p> nodes contain only recommended
                    # articles. Prefer the article meta excerpt in that case.
                    if not headline or overlap >= 0.12:
                        candidates.append(body[:1800])
        if urlsplit(response.url).hostname == 'www.kao.com':
            body = ' '.join(node.get_text(' ', strip=True) for node in soup.select('.corp-paragraph-01 p'))
            if body:
                candidates.append(body[:1800])
        candidates = [text for text in candidates if len(text) >= 60]
        details['excerpt'] = max(candidates, key=len)[:1800] if candidates else ''
        heading = soup.find('h1')
        title = normalize_text(heading.get_text()) if heading else ''
        body = normalize_text(details['excerpt'])
        # Wrapper metadata such as “this is the article page for <title>” is
        # not a body. It must never satisfy verification merely by length.
        if title and title in body and len(body.replace(title, '')) < 35:
            details['excerpt'] = ''
        return details
    except Exception:
        return {}


def prepare_official_item(item, *, fetch_details=True):
    """Keep a bound official release date if detail HTML has no metadata."""
    item = item.copy()
    item['extraction_version'] = EXTRACTION_VERSION
    details = fetch_article_details(item['url']) if fetch_details else {}
    excerpt = details.get('excerpt') or item.get('source_excerpt', '')
    # An earlier, explicitly published article date defeats a newer index date.
    if details.get('publication_date_status') == 'verified' and details['publisher_date'] <= item['publisher_date']:
        item['index_publication_evidence'] = {k: v for k, v in item.items() if k.startswith('publication_date_')}
        item.update({k: v for k, v in details.items() if k != 'excerpt'})
        item['date'] = item['publisher_date']
        item['published_at'] = item['publisher_published_at']
    item['source_excerpt'] = excerpt
    item['summary'] = excerpt
    item['fulltext_status'] = 'excerpt_extracted' if len(excerpt) >= 60 else 'unavailable'
    if details.get('excerpt_format'):
        item['excerpt_format'] = details['excerpt_format']
    title = item['title']
    # A product release mentioning patented technology is still news, not a
    # newly published patent. Patent-library entries come from patent records.
    subject = re.sub(r'特許|patent', '', title, flags=re.I)
    category, name = map_category(subject)
    if category not in {'③', '④'} and any(term in (title + ' ' + excerpt[:600]).lower() for term in (
            'ウェットシート', 'ウエットシート', 'おしりふき', 'ウェットティ', 'ウエットティ')):
        category = '⑤'
    elif 'ペーパーふきん' in excerpt[:600] or 'ペーパータオル' in excerpt[:600]:
        category = '⑥'
    application = equipment_section(title + ' ' + excerpt[:550])
    if item['company'] == '瑞光' or application == 'machine':
        category = '③'
    elif application in {'packaging', 'palletizer'} or re.search('段ボールケース|包装用|包装PTP', title):
        category = '④'
    elif item['company'] == 'Valmet' and re.search(r'\b(pulp|paper mill)\b', title, re.I):
        category = '③'
    elif item['company'] in EQUIPMENT_COMPANIES and equipment_section(title + ' ' + item['company']):
        category = '③' if EQUIPMENT_COMPANIES[item['company']] == 'machine' else '④'
    elif category == '①' and item['company'] in {'大王製紙', '日本製紙', '王子ホールディングス'}:
        category = '②'
    item.update(category_id=category, category_name=CATEGORY_NAMES[category], info_type=determine_info_type(subject))
    item['fingerprint'] = article_fingerprint(item)
    return item


def fetch_article_excerpt(url: str, *, session: Any = None) -> str:
    return fetch_article_details(url, session=session).get('excerpt', '')


def enrich_item(item: dict[str, Any]) -> dict[str, Any]:
    item['extraction_version'] = EXTRACTION_VERSION
    discovery_url = item.get("url", "")
    resolved = article_url(resolve_google_news_url(discovery_url))
    flags = set(item.get("quality_flags", []))
    if resolved and "news.google.com" not in urlsplit(resolved).netloc:
        item.setdefault("discovery_url", discovery_url)
        item["url"] = resolved
        flags.discard("aggregator_url")
        details = fetch_article_details(resolved)
        excerpt = details.pop('excerpt', '')
        item.update(details)
        item.setdefault('rss_published_at', item.get('published_at'))
        if details.get('publication_date_status') == 'verified':
            if item.get('date') != details['publisher_date']:
                flags.add('publisher_date_corrected')
            item['date'] = details['publisher_date']
            item['published_at'] = details['publisher_published_at']
            flags.discard('publication_date_unverified')
        else:
            item['publication_date_status'] = 'unverified'
            flags.add('publication_date_unverified')
        if excerpt and normalize_text(excerpt) != normalize_text(item.get("title", "")):
            item["summary"] = excerpt
            item['source_excerpt'] = excerpt
            flags.discard("title_only_summary")
            flags.discard('fulltext_unavailable')
            item["fulltext_status"] = "excerpt_extracted"
        else:
            flags.add("fulltext_unavailable")
            item["fulltext_status"] = "unavailable"
    else:
        item['publication_date_status'] = 'unverified'
        flags.add('publication_date_unverified')
        flags.add("original_url_unresolved")
        item["fulltext_status"] = "unavailable"
    item["quality_flags"] = sorted(flags)
    item["fingerprint"] = article_fingerprint(item)
    return item


def enrich_items(items: list[dict[str, Any]], limit: int = MAX_ENRICH_ARTICLES) -> list[dict[str, Any]]:
    if not items or limit <= 0:
        return items
    selected = items[:limit]
    enriched: dict[int, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=min(5, len(selected))) as executor:
        futures = {executor.submit(enrich_item, item.copy()): index for index, item in enumerate(selected)}
        for future in as_completed(futures):
            index = futures[future]
            try:
                enriched[index] = future.result()
            except Exception:
                fallback = selected[index]
                fallback["quality_flags"] = sorted(set(fallback.get("quality_flags", [])) | {"enrichment_error"})
                enriched[index] = fallback
    return [enriched.get(index, item) for index, item in enumerate(items)]


def fetch_google_news_rss(
    query: str,
    *,
    max_items: int = MAX_ITEMS_PER_QUERY,
    max_age_days: int = MAX_AGE_DAYS,
    academic: bool = False,
    language: str = 'ja',
    group: str = 'general',
    diagnostics: dict | None = None,
    now: datetime | None = None,
    feed_parser: Any = None,
) -> list[dict[str, Any]]:
    parser = feed_parser or feedparser
    if parser is None:
        raise RuntimeError("feedparser is not installed; run: pip install -r requirements.txt")

    reference_time = (now or utc_now()).astimezone(timezone.utc)
    cutoff = reference_time - timedelta(days=max_age_days)
    feed_url = build_feed_url(query, max_age_days, language)
    if feed_parser is None:
        response = requests.get(feed_url, timeout=HTTP_TIMEOUT_SECONDS,
                                headers={'User-Agent': 'industry-report/3.0 (+GitHub Actions)'})
        response.raise_for_status()
        feed = parser.parse(response.content)
    else:
        feed = parser.parse(feed_url, request_headers={"User-Agent": "industry-report/3.0"})
    if getattr(feed, "bozo", False) and not getattr(feed, "entries", []):
        raise RuntimeError(f"RSS parse failed for query: {query}")

    diagnostic = diagnostics if diagnostics is not None else {}
    diagnostic.update(raw=len(getattr(feed, 'entries', [])), inspected=0, date_eligible=0, rejected={})
    results: list[dict[str, Any]] = []
    for entry in list(getattr(feed, "entries", []))[:max_items]:
        diagnostic['inspected'] += 1
        published = parse_published_at(entry)
        if published is None:
            continue
        if published < cutoff or published > reference_time + timedelta(hours=12):
            continue
        diagnostic['date_eligible'] += 1

        source_name, source_url = extract_source(entry)
        title = title_without_source(entry.get("title", ""), source_name)
        if not title:
            continue
        raw_summary = strip_html(entry.get("summary") or entry.get("description") or "")
        summary = title_without_source(raw_summary, source_name)
        relevant, flags = assess_relevance(title, summary, source_name, academic=academic)
        probe = (flags == ['no_industry_signal'] and group in {'machine', 'packaging', 'wet', 'tissue', 'palletizer'}
                 and re.search(r'導入事例|採用事例|納入実績|設備更新|工場新設|case study|commissioning', title, re.I)
                 and diagnostic.get('body_probes', 0) < 2)
        if probe:
            diagnostic['body_probes'] = diagnostic.get('body_probes', 0) + 1
        elif not relevant:
            reason = flags[0] if flags else 'unknown'
            diagnostic['rejected'][reason] = diagnostic['rejected'].get(reason, 0) + 1
            continue

        if normalize_text(summary) == normalize_text(title) or len(summary) < 20:
            summary = title
            flags.append("title_only_summary")

        discovery_url = canonicalize_url(entry.get("link", ""))
        if urlsplit(discovery_url).netloc.endswith("news.google.com"):
            flags.append("aggregator_url")

        text = f"{title} {summary}"
        company = extract_company(text)
        category_id, category_name = map_category(text, academic=academic)
        published_jst = published.astimezone(JST)
        item = {
            "title": title,
            "summary": summary,
            "company": company,
            "date": published_jst.strftime("%Y-%m-%d"),
            "published_at": isoformat_utc(published),
            "collected_at": isoformat_utc(reference_time),
            "category_id": category_id,
            "rss_published_at": isoformat_utc(published),
            "publication_date_status": "unverified",
            "category_name": category_name,
            "info_type": "特許" if academic and "特許" in text else determine_info_type(text),
            "url": discovery_url,
            "source_name": source_name or urlsplit(source_url).netloc or "Google News",
            "source_url": source_url,
            "discovery_provider": "Google News RSS",
            "discovery_query": query,
            "discovery_language": language,
            "discovery_group": group,
            "free_review_only": bool(probe),
            "confidence": source_confidence(source_name, source_url, flags),
            "quality_flags": sorted(set(flags)),
        }
        if academic:
            item.update({"is_academic": True, "permanent_record": True})
        item["fingerprint"] = article_fingerprint(item)
        results.append(item)
    return results


# Backwards-compatible name used by earlier code/tests.
fetch_from_google_news_rss = fetch_google_news_rss


def deduplicate(items: Iterable[dict[str, Any]], existing: Iterable[dict[str, Any]] = ()) -> list[dict[str, Any]]:
    def identity(item):
        # Older cached title fingerprints may collide for unrelated filings.
        return (article_fingerprint(item) if item.get('patent_number')
                else item.get('fingerprint') or article_fingerprint(item))

    existing = list(existing)
    existing_urls = {canonicalize_url(item.get("url", "")) for item in existing if item.get("url")}
    existing_fingerprints = {identity(item) for item in existing}
    chosen: dict[str, dict[str, Any]] = {}
    confidence_rank = {"低": 0, "中": 1, "高": 2}

    def quality(item: dict[str, Any]) -> tuple[int, int, int, int]:
        return (
            int(verified_news(item)),
            confidence_rank.get(item.get("confidence", ""), 0),
            1 if item.get("fulltext_status") == "excerpt_extracted" else 0,
            len(item.get("summary", "")),
        )

    for item in items:
        url = canonicalize_url(item.get("url", ""))
        fingerprint = identity(item)
        if (url and url in existing_urls) or fingerprint in existing_fingerprints:
            continue
        old_key = fingerprint
        normalized_title = normalize_text(title_without_source(item.get("title", ""), item.get("source_name", "")))
        for candidate_key, candidate in chosen.items():
            if url and canonicalize_url(candidate.get('url', '')) == url:
                old_key = candidate_key
                break
            if candidate.get('patent_number') or item.get('patent_number'):
                continue  # Two same-day filings can have exactly the same title.
            if candidate.get("date") != item.get("date"):
                continue
            candidate_title = normalize_text(title_without_source(candidate.get("title", ""), candidate.get("source_name", "")))
            if min(len(normalized_title), len(candidate_title)) >= 18 and SequenceMatcher(None, normalized_title, candidate_title).ratio() >= 0.84:
                old_key = candidate_key
                break
        old = chosen.get(old_key)
        if old is None or quality(item) > quality(old):
            if old is not None and old_key != fingerprint:
                chosen.pop(old_key, None)
            chosen[fingerprint] = item
    return sorted(chosen.values(), key=lambda item: item.get("published_at", ""), reverse=True)


def collect_news(
    *,
    query_limit: int | None = None,
    max_items: int = MAX_ITEMS_PER_QUERY,
    now: datetime | None = None,
    feed_parser: Any = None,
    enrich: bool = True,
    enrich_limit: int = MAX_ENRICH_ARTICLES,
    existing: Iterable[dict[str, Any]] = (),
    diagnostics: dict | None = None,
    include_official: bool = True,
) -> tuple[list[dict[str, Any]], list[str]]:
    diagnostics = diagnostics if diagnostics is not None else {}
    existing = list(existing)
    official = []
    errors: list[str] = []
    if include_official and feed_parser is None:
        from official_sources import collect_official_news
        official, source_health = collect_official_news(now=now)
        diagnostics['official_sources'] = source_health
        for health in source_health:
            print(f"[OFFICIAL] {health['source']}: {health['accepted']} candidates ({health['status']})")
            if health['status'] == 'error':
                errors.append(f"{health['source']}: {health['error']}")
        cached = {canonicalize_url(it['url']): it for it in existing if it.get('url') and verified_news(it)
                  and it.get('fulltext_status') == 'excerpt_extracted' and it.get('extraction_version', 0) >= EXTRACTION_VERSION}
        # Retention and discovery do not authorize spending the daily fetch
        # budget on months-old releases. Revisit only the recent search window.
        reference = (now or utc_now()).astimezone(JST).date()
        official = deduplicate(it for it in official if 0 <= (reference - datetime.fromisoformat(it['date']).date()).days < 5)
        pending = [it for it in official if canonicalize_url(it['url']) not in cached]
        if enrich:
            with ThreadPoolExecutor(max_workers=5) as executor:
                pending = list(executor.map(prepare_official_item, pending))
        else:
            pending = [prepare_official_item(it, fetch_details=False) for it in pending]
        official = [cached[canonicalize_url(it['url'])] for it in official if canonicalize_url(it['url']) in cached] + pending
        diagnostics['official_verified'] = sum(verified_news(it) for it in official)
    jobs = [dict(query=q, max_age_days=MAX_AGE_DAYS, language='en' if q.startswith('(tissue') or 'P&G Japan' in q else 'ja', group='general')
            for q in SEARCH_QUERIES_GENERAL + SEARCH_QUERIES_SPECIALTY]
    jobs += expanded_queries()
    jobs += [dict(query=q, max_age_days=ACADEMIC_MAX_AGE_DAYS, language='ja', group='academic', academic=True) for q in ACADEMIC_QUERIES]
    if query_limit is not None:
        jobs = jobs[:query_limit]
    collected: list[dict[str, Any]] = []
    rss_health = []
    def run_query(job):
        health = {**job, 'accepted': 0}
        try:
            rows = fetch_google_news_rss(
                **job, max_items=max_items, now=now, feed_parser=feed_parser, diagnostics=health,
            )
            health.update(accepted=len(rows), status='ok')
            return rows, health
        except Exception as exc:  # One failed feed must not abort the full daily run.
            health.update(status='error', error=str(exc))
            return [], health

    with ThreadPoolExecutor(max_workers=4) as executor:
        for index, (rows, health) in enumerate(executor.map(run_query, jobs), start=1):
            collected.extend(rows)
            rss_health.append(health)
            if health['status'] == 'error':
                errors.append(f"{health['query']}: {health['error']}")
            print(f"[{index:03d}/{len(jobs):03d}] {len(rows):2d} candidates ({health['status']}): {health['query'][:72]}")
    diagnostics['rss_candidates'] = len(deduplicate(collected))
    if include_official and feed_parser is None:
        from publisher_feeds import collect_publisher_feeds
        direct, health = collect_publisher_feeds(now=now)
        diagnostics['publisher_feeds'] = health
        collected.extend(direct)
        for row in health:
            if row['status'] == 'error':
                errors.append(f"{row['source']}: {row['error']}")
    unique = deduplicate(collected)
    diagnostics['rss_sources'] = rss_health
    diagnostics['discovery_candidates'] = len(unique)
    # Verified cached articles must not consume the bounded publisher-fetch
    # budget every morning. Search discovery URLs are also kept as identities.
    cached_urls = {canonicalize_url(it.get(key, '')) for it in existing + official if verified_news(it)
                   and it.get('fulltext_status') == 'excerpt_extracted'
                   and it.get('extraction_version', 0) >= EXTRACTION_VERSION
                   for key in ('url', 'discovery_url') if it.get(key)}
    unique = [it for it in unique if canonicalize_url(it.get('url', '')) not in cached_urls]
    unique.sort(key=lambda it: it.get('published_at', ''), reverse=True)
    # Round-robin topic buckets so a flood of one category cannot consume all
    # publisher-verification slots before machinery is ever inspected.
    buckets = {}
    for item in unique:
        buckets.setdefault(item.get('discovery_group', 'general'), []).append(item)
    unique = [bucket[i] for i in range(max(map(len, buckets.values()), default=0))
              for bucket in buckets.values() if i < len(bucket)]
    if enrich:
        print(f"Enriching up to {min(enrich_limit, len(unique))} unique articles with publisher URLs/text...")
        unique = enrich_items(unique, limit=enrich_limit)
        unique = deduplicate(unique)
    diagnostics['discovery_verified'] = sum(verified_news(it) for it in unique)
    diagnostics['rss_verified'] = sum(verified_news(it) for it in unique if it.get('discovery_provider') == 'Google News RSS')
    diagnostics['rss_raw'] = sum(h.get('raw', 0) for h in rss_health)
    diagnostics['by_group'] = {group: {
        'queries': sum(h['group'] == group for h in rss_health),
        'raw': sum(h.get('raw', 0) for h in rss_health if h['group'] == group),
        'candidates': sum(h['accepted'] for h in rss_health if h['group'] == group),
        'verified': sum(verified_news(it) for it in unique if it.get('discovery_group') == group),
    } for group in sorted({h['group'] for h in rss_health})}

    patent_rows: list[dict[str, Any]] = []
    try:
        patent_rows = fetch_google_patents(now=now, existing=existing, diagnostics=diagnostics)
        report = diagnostics.get('patent_review', {})
        errors.extend('patents: ' + err for err in report.get('errors', []))
        print(f"[PATENT] confirmed={len(patent_rows)} pending={len(report.get('pending', []))} "
              f"outside daily window={len(report.get('watch_only', []))}")
    except Exception as exc:
        message = f"Google Patents direct query: {exc}"
        errors.append(message)
        print(f"[PATENT] ERROR: {message}")
    patent_rows = deduplicate(patent_rows)[:MAX_PATENTS_TOTAL]
    unique = deduplicate(official + unique + patent_rows)
    return unique, errors


def load_existing(path: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    if not os.path.exists(path):
        return [], [], []
    with open(path, "r", encoding="utf-8") as handle:
        raw = json.load(handle)
    if isinstance(raw, list):
        return raw, [], []
    if "dates" in raw:
        regular = [item for bucket in raw.get("dates", {}).values() for item in bucket]
        return regular, raw.get("patents", []), raw.get("highlights", [])
    return raw.get("items", []), [], raw.get("highlights", [])


def prune_items(items: Iterable[dict[str, Any]], *, days: int, now: datetime | None = None) -> list[dict[str, Any]]:
    cutoff = (now or utc_now()).astimezone(JST).date() - timedelta(days=days)
    kept = []
    for item in items:
        try:
            item_date = datetime.strptime(item.get("date", ""), "%Y-%m-%d").date()
        except (TypeError, ValueError):
            continue
        if item_date >= cutoff:
            kept.append(item)
    return kept


def save_data(path: str, regular: list[dict[str, Any]], patents: list[dict[str, Any]], highlights: list[dict[str, Any]]) -> None:
    dates: dict[str, list[dict[str, Any]]] = {}
    for item in sorted(regular, key=lambda row: row.get("published_at", row.get("date", "")), reverse=True):
        dates.setdefault(item["date"], []).append(item)
    payload = {
        "schema_version": 2,
        "last_updated": isoformat_utc(utc_now()),
        "highlights": highlights,
        "dates": dates,
        "patents": patents,
    }
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp_path = f"{path}.tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    os.replace(temp_path, path)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fetch recent tissue and hygiene industry news")
    parser.add_argument("--dry-run", action="store_true", help="fetch and print results without modifying data")
    parser.add_argument("--query-limit", type=int, default=None, help="run only the first N queries")
    parser.add_argument("--max-items", type=int, default=MAX_ITEMS_PER_QUERY, help="maximum RSS entries inspected per query")
    parser.add_argument("--no-enrich", action="store_true", help="skip publisher URL and article excerpt extraction")
    parser.add_argument("--enrich-limit", type=int, default=MAX_ENRICH_ARTICLES, help="maximum articles enriched per run")
    parser.add_argument("--json-output", help="write dry-run results to this JSON file")
    parser.add_argument("--data-dir", help="isolated data directory for integration testing")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    script_dir = os.path.dirname(os.path.abspath(__file__))
    data_path = os.path.normpath(os.path.join(args.data_dir or os.path.join(script_dir, '..', 'data'), 'news_data.json'))
    regular, patents, highlights = load_existing(data_path)
    diagnostics = {'collected_at': isoformat_utc(utc_now())}
    if not args.dry_run:
        # Legacy records have only a search-feed date. Check them before they
        # can be selected or suppress a newly discovered publisher record.
        reference = utc_now().astimezone(JST).date()
        pending = [row for row in regular if not verified_news(row)
                   and row.get('date') and 0 <= (reference - datetime.fromisoformat(row['date']).date()).days <= 6]
        checked = enrich_items(pending, limit=len(pending))
        pending_ids = {id(row) for row in pending}
        regular = [row for row in regular if id(row) not in pending_ids] + checked
    vault_path = os.path.join(os.path.dirname(data_path), 'permanent_vault.json')
    vault = []
    if os.path.isfile(vault_path):
        with open(vault_path, encoding='utf-8') as handle:
            vault = json.load(handle)
    fresh, errors = collect_news(
        query_limit=args.query_limit,
        max_items=args.max_items,
        enrich=not args.no_enrich,
        enrich_limit=args.enrich_limit,
        existing=regular + patents + vault,
        diagnostics=diagnostics,
    )
    # Upgrade legacy/unverified copies rather than letting them suppress a
    # verified direct-publisher record with the same URL.
    upgrades = {canonicalize_url(it.get('url', '')): it for it in fresh if verified_news(it)}
    regular = [it for it in regular if canonicalize_url(it.get('url', '')) not in upgrades]
    fresh = deduplicate(fresh, regular + patents)
    diagnostics['new_verified_news'] = sum(verified_news(it) for it in fresh if not it.get('permanent_record'))

    if args.json_output:
        output_path = os.path.abspath(args.json_output)
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as handle:
            json.dump({"items": fresh, "errors": errors, "diagnostics": diagnostics}, handle, ensure_ascii=False, indent=2)

    fresh_patents = sum(1 for item in fresh if item.get("info_type") == "特許")
    print(
        f"Accepted {len(fresh)} new unique records "
        f"({len(fresh) - fresh_patents} news/research, {fresh_patents} patents); source errors: {len(errors)}"
    )
    for item in fresh[:10]:
        print(f"  {item['date']} [{item['confidence']}] {item['source_name']}: {item['title'][:90]}")

    if args.dry_run:
        print("Dry run: data/news_data.json was not modified.")
        return 0 if fresh or not errors else 1

    if 'patent_review' in diagnostics:
        review = diagnostics.pop('patent_review')
        with open(os.path.join(os.path.dirname(data_path), 'patent_review.json'), 'w', encoding='utf-8') as handle:
            json.dump(review, handle, ensure_ascii=False, indent=2)
        diagnostics['patents'] = {k: len(review[k]) for k in ('confirmed', 'pending', 'watch_only')}
        diagnostics['patents']['complete'] = review['complete']
    if errors and not fresh:
        print("All usable feed results failed; existing data was left unchanged.")
        return 1

    new_regular = [item for item in fresh if not item.get("permanent_record")]
    new_patents = [item for item in fresh if item.get("permanent_record")]
    regular = prune_items(regular + new_regular, days=SPECIALTY_MAX_AGE_DAYS)
    patents = prune_items(patents + new_patents, days=PATENT_MAX_AGE_DAYS)
    save_data(data_path, deduplicate(regular), deduplicate(patents), highlights)
    with open(os.path.join(os.path.dirname(data_path), 'collection_health.json'), 'w', encoding='utf-8') as handle:
        json.dump({**diagnostics, 'errors': errors}, handle, ensure_ascii=False, indent=2)
    print(f"Saved {len(regular)} regular articles and {len(patents)} academic/patent articles.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
