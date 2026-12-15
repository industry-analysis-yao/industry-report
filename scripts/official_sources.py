"""Dated manufacturer news indexes, independent of search-engine coverage.

Only a date bound to the SAME title/link in a registered publisher index is
publication evidence. Page build dates, JSON mod_on and PDF metadata are not.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit
import re

import requests
from bs4 import BeautifulSoup
from news_dates import JST, DATE_VERSION, parse_date
from source_catalog import equipment_section, robot_scope_exclusion

KAO_INDEX = 'https://www.kao.com/content/dam/article/newsindex/v4.content.wcm_kao.sites.kao.www-kao-com.jp.ja.newsroom.news.1.json'
NIPPON_INDEX = 'https://www.nipponpapergroup.com/data/news_data_ja.json'

# These additions are for the free review queue, with an explicit source
# identity so extending coverage never opts a new feed into paid drafting.
EXTRA_INDEXES = [
    ('ishida', 'イシダ', 'https://www.ishida.com/news/'),
    ('okura', 'オークラ輸送機', 'https://www.okurayusoki.co.jp/news/'),
    ('rengo', 'レンゴー', 'https://www.rengo.co.jp/news/'),
    ('valmet_all', 'Valmet', 'https://www.valmet.com/media/news/press-releases/'),
    ('sumibe', '住友ベークライト', 'https://www.sumibe.co.jp/topics/{year}/index.html'),
    ('nepia', '王子ネピア', 'https://www.nepia.co.jp/'),
    ('livedo', 'リブドゥコーポレーション', 'https://www.livedo.jp/'),
    ('marutomi', '丸富製紙', 'https://www.marutomi-seishi.co.jp/'),
    ('tokushu', '特種東海製紙', 'https://www.tt-paper.co.jp/news/'),
    ('omori_news', '大森機械工業', 'https://www.omori.co.jp/news/'),
    ('showa', '昭和紙工', 'https://www.showa-shiko.co.jp/'),
    ('gdm', 'GDM', 'https://www.gdm-spa.com/en/news'),
]
FREE_INDEXES = {key for key, _, _ in EXTRA_INDEXES} | {'universal', 'zuiko'}


def clean(value):
    return re.sub(r'\s+', ' ', BeautifulSoup(value or '', 'html.parser').get_text(' ', strip=True)).strip()


def parse_index(source, content, index_url):
    """Return bound (title, URL, publication date, excerpt) records; no IO."""
    if source == 'orbbec':
        return [(clean(r['title']['rendered']), r['link'], r['date_gmt'] + 'Z', clean(r['excerpt']['rendered']))
                for r in content if r.get('status') == 'publish']
    if source == 'nippon':
        return [(clean(r.get('title')), urljoin(index_url, r.get('url', '')),
                 r.get('pub_on'), clean(r.get('body')))
                for r in content.get('article', []) if r.get('url') and r.get('url_type') != 'none']
    if source == 'kao':
        # 更新情報 links often target a rolling archive rather than this release.
        return [(clean(r.get('title')), r['link']['url'], r.get('time'), clean(r.get('summary')))
                for r in content.get('items', []) if r.get('link', {}).get('url')
                and r.get('label', {}).get('title') != '更新情報']
    soup = BeautifulSoup(content, 'html.parser')
    if source == 'showa':
        rows = []
        for dt in soup.select('dl > dt'):
            dd = dt.find_next_sibling()
            link = dd.select_one('a[href]') if dd and dd.name == 'dd' else None
            if link:
                rows.append((link.get_text(strip=True), urljoin(index_url, link['href']),
                             dt.get_text(strip=True), ''))
        return rows
    selectors = {
        'ishida': ('a.m-list-news__link[href]', None, '.m-list-news__text', 'time'),
        'okura': ('a[href]:has(.date):has(.title)', None, '.title', '.date'),
        'rengo': ('a[href]:has(span.date)', None, '.txt', 'span.date'),
        'valmet_all': ('tr.listing-item', 'a[href]', 'a[href]', 'time'),
        'sumibe': ('a.link[href]', None, 'span.title', 'span.date'),
        'nepia': ('a[href]:has(.rt_cf_n_date)', None, '.rt_cf_n_title', '.rt_cf_n_date'),
        'livedo': ('a[href]:has(time.e-time)', None, '.e-lbl', 'time.e-time'),
        'marutomi': ('a.article-box[href]', None, '.text', '.date'),
        'tokushu': ('a[href]:has(.news-item__date)', None, '.news-item__title', 'time'),
        'omori_news': ('a.news-archive__item[href]', None, '.news-archive__name', '.news-archive__date'),
        'gdm': ('a.news-block[href]', None, 'h3', 'time'),
        'unicharm': ('li.uc-item', 'a[href]', '.uc-title', '.uc-date'),
        'daio': ('li.clearfix', 'p.title a[href]', 'p.title a', 'p.date time'),
        'zuiko': ('li.news_item', 'a.news_link', '.news_text', '.news_date'),
        'oji': ('li.c-newslist__item', 'a.c-newslist__anchor', '.c-newslist__subject', 'time'),
        'fuji': ('article.item', 'a[href]', 'h3.title', '.time'),
        'yaskawa': ('dl', 'dd a[href]', 'dd a[href]', 'dt b'),
        'omori': ('a.home-slider__item', None, '.home-slider__name', '.home-slider__date'),
        'kawashima': ('a.newsList', None, '.title', '.date span'),
        'universal': ('.sir-card-body, sirius-card-article', 'a.sir-card__link, a.card-article-link', 'h3', 'time'),
        'valmet': ('.content-card', 'a.card', 'h3.card-title', 'time'),
        'andritz': ('a:has(.ci-teaser-content)', None, '.h-4', '.ci-kicker'),
        'aandd': ('.newsbox', 'a[href]', '.txt', '.data'),
        'panasonic_connect': ('.newsroom_news', '.title a[href]', '.title', '.date'),
        'konica': ('.newsroom-release-list', '.newsroom-release-list__txt__ttl a[href]', '.newsroom-release-list__txt__ttl', '.newsroom-release-list__txt__date'),
        'siriusvision': ('a[href]:has(> time):has(> h2)', None, 'h2', 'time'),
        'miyakoshi': ('.p-article04__inner', '.p-article04__title a[href]', '.p-article04__title', 'time'),
        'crecia': ('div.container:has(> dt time):has(> dd a[href])', 'dd a[href]', 'dd a[href]', 'dt time'),
        'pacraft': ('.c-link-list_item', 'a[href]', '.title', '.date'),
    }
    row_selector, link_selector, title_selector, date_selector = selectors[source]
    rows = []
    for row in soup.select(row_selector):
        link = row.select_one(link_selector) if link_selector else row
        title, date = row.select_one(title_selector), row.select_one(date_selector)
        if link and title and date:
            # Daio's datetime is WordPress's edit timestamp; the visible date is
            # the publisher's release date (e.g. edit Sep4, published Sep7).
            raw_date = date.get_text(' ', strip=True)
            if source == 'fuji' and re.fullmatch(r'\d{2}\.\d{2}\.\d{2}', raw_date):
                raw_date = '20' + raw_date
            rows.append((title.get('title') or title.get_text(' ', strip=True),
                         urljoin(index_url, link['href']), raw_date, ''))
    return rows


def official_relevance(title, company, body=''):
    """Evaluate the release subject, NOT footer/navigation or generic boilerplate."""
    text = title.lower()
    if robot_scope_exclusion(title, body):
        return False
    if re.search(r'年末年始|採用活動|サイト.{0,5}リニューアル|絵画コンテスト|建物さんぽ|ふるさと納税', title):
        return False
    if ('研究' in title or '調査' in title or '疲労感' in title) and body and re.search(
            r'作業者|建設現場|被験者', body[:350]) and not re.search(
            r'紙おむつ|生理用品|不織布|吸収体|衛生用品|ティシュ|ティッシュ|製紙|包装機', title + body[:600]):
        return False
    excluded = ('ペットフード', 'キャットフード', 'ドッグフード', '猫用フード', '犬用フード',
                '愛犬用', '愛猫用', 'おやつ', '猫砂', 'ゴルフ', 'ゴルファー', 'カプセルトイ',
                'スキンケア', '化粧品', 'ソフィーナ', '美容液', '乳液', 'シャンプー', '洗濯洗剤', '柔軟剤',
                '夏季休業', '感謝祭', 'ダンス部', 'フォトコンテスト', '短歌', '呼吸器疾患', 'x線動態', '診断基盤')
    if any(term in text for term in excluded):
        return False
    if company in {'Valmet', 'GDM'} and re.search(r'\b(pulp|paper mill|tissue|nonwoven|converting|diaper|hygiene)\b', text):
        return True
    if company == 'レンゴー' and '段ボール' in title and '寄贈' in title:
        return bool(re.search(r'デジタル印刷|包装技術|緩衝設計', body[:900]))
    if equipment_section(title):
        return True
    if company in {'イシダ', 'オークラ輸送機', '大森機械工業', '瑞光', 'フジキカイ', '川島製作所', 'PACRAFT'}:
        if equipment_section(body[:700]):
            return True
    signals = ('おむつ', 'オムツ', 'ナプキン', '生理', '月経', 'ソフィ', 'sofy', 'ムーニー',
               'マミーポコ', 'グーン', 'エリス', 'ロリエ', 'マスク', '失禁', '衛生',
               'ポイズ', '吸水ケア', '尿とりパッド', '紙パンツ', 'アテント',
               'ティシュ', 'ティッシュ', 'ティシュー', 'ウエット', 'ウェット', 'おしりふき',
               '家庭紙', 'ペーパー', 'ふきん', 'ハンドタオル', '不織布', 'パルプ', '吸収',
               '加工機', '包装', 'tokyo pack', '設備', '自動化', '製造', '生産', '工場', '火災',
               '投資', '買収', '業績', '決算', '損失', '事業', '株式', '需要計画',
               '研究', '技術', '新素材', 'セルロース', 'バイオ', 'リサイクル', '再資源',
               '環境', '脱炭素', 'esg', 'gx', '人権', 'サプライ', 'ppe', 'packplus',
               '画像検査', '印刷検査', '品質検査', '幹線輸送', '共同配送', '段ボール', '紙器')
    return any(term in text for term in signals) or (company in {'Valmet', 'ANDRITZ'} and
        any(term in text for term in ('tissue', 'nonwoven', 'converting', 'airlay', 'spunlace', 'diaper')))


def index_item(title, url, raw_date, excerpt, *, company, source, index_url, now):
    published = parse_date(raw_date)
    if not published or not title or urlsplit(url).scheme not in {'http', 'https'}:
        return None
    age = (now.astimezone(JST).date() - published.astimezone(JST).date()).days
    if not 0 <= age <= 60:
        return None
    # Case-study titles frequently name only the customer. Fetch the body
    # of recent ambiguous announcements, then run scope checks again.
    probe = not official_relevance(title, company)
    if probe and (age >= 5 or not re.search(
            r'導入事例|納入事例|採用事例|段ボール|量産|規格変更|事例紹介|納入実績', title)):
        return None
    date = published.astimezone(JST).date().isoformat()
    timestamp = published.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
    return {
        'title': title, 'url': url, 'company': '日本製紙クレシア' if 'クレシア' in title else company, 'date': date,
        'published_at': timestamp, 'publisher_date': date, 'publisher_published_at': timestamp,
        'publication_date_status': 'verified', 'publication_date_source': 'official_index:' + source,
        'publication_date_url': index_url, 'publication_date_raw': raw_date,
        'publication_date_version': DATE_VERSION,
        'source_name': company + ' 公式発表', 'source_url': index_url,
        'source_kind': 'manufacturer_official', 'region': 'International' if source in {'universal', 'valmet', 'valmet_all', 'andritz', 'orbbec', 'gdm'} else 'Japan',
        'free_review_only': source in FREE_INDEXES or probe,
        'summary': excerpt, 'source_excerpt': excerpt, 'summary_method': 'publisher_excerpt',
        'confidence': '高', 'quality_flags': [], 'permanent_record': False,
        'discovered_at': now.isoformat(),
    }


def collect_official_news(*, now=None, get=None, sources=None):
    now = now or datetime.now(timezone.utc)
    get = get or requests.get
    sources = sources if sources is not None else [
        ('unicharm', 'ユニ・チャーム', f'https://www.unicharm.co.jp/ja/company/news/{year}.html')
        for year in sorted({now.year, (now - timedelta(days=60)).year}, reverse=True)
    ] + [
        ('nippon', '日本製紙', NIPPON_INDEX),
        ('kao', '花王', KAO_INDEX),
        ('daio', '大王製紙', 'https://www.daio-paper.co.jp/news/'),
        ('oji', '王子ホールディングス', 'https://www.ojiholdings.co.jp/news/'),
        ('zuiko', '瑞光', 'https://www.zuiko.co.jp/news/'),
        ('fuji', 'フジキカイ', 'https://www.fujikikai-inc.co.jp/news'),
        ('yaskawa', '安川電機', f'https://www.yaskawa.co.jp/date/{now.year}'),
        ('omori', '大森機械工業', 'https://www.omori.co.jp/'),
        ('kawashima', '川島製作所', 'https://www.kawashima-pack.co.jp/'),
        ('universal', 'Universal Robots', 'https://www.universal-robots.com/news-and-media/news-center/'),
        ('valmet', 'Valmet', 'https://www.valmet.com/tissue/tissue-news/'),
        ('andritz', 'ANDRITZ', 'https://www.andritz.com/newsroom-en/nonwoven-and-textile'),
        ('orbbec', 'Orbbec', 'https://www.orbbec.com/wp-json/wp/v2/news?per_page=30&orderby=date&order=desc'),
        ('aandd', 'エー・アンド・デイ', 'https://www.aandd.co.jp/whatsnew/'),
        ('panasonic_connect', 'パナソニックコネクト', 'https://connect.panasonic.com/jp-ja/newsroom'),
        ('konica', 'コニカミノルタ', 'https://www.konicaminolta.com/jp-ja/newsroom/'),
        ('siriusvision', 'シリウスビジョン', 'https://siriusvision.co.jp/news/'),
        ('miyakoshi', 'ミヤコシ', 'https://miyakoshi.co.jp/news/'),
        ('crecia', '日本製紙クレシア', 'https://www.crecia.co.jp/'),
        # The exhibition table contains event dates, not publication dates.
        # Only the dated news/topics indexes are publication evidence.
        ('pacraft', 'PACRAFT', 'https://pacraft-global.com/news/'),
        ('pacraft', 'PACRAFT', 'https://pacraft-global.com/topics/'),
    ] + [(key, company, link.format(year=now.astimezone(JST).year))
         for key, company, link in EXTRA_INDEXES]

    def fetch(spec):
        source, company, index_url = spec
        diagnostic = {'source': source, 'url': index_url, 'parsed': 0, 'accepted': 0}
        try:
            response = get(index_url, timeout=25, headers={'User-Agent': 'industry-report/3.0'})
            response.raise_for_status()
            payload = response.json() if source in {'nippon', 'kao', 'orbbec'} else response.content
            final_url = getattr(response, 'url', None)
            rows = parse_index(source, payload, final_url if isinstance(final_url, str) else index_url)
            diagnostic['parsed'] = len(rows)
            if not rows:
                raise ValueError('No dated rows found; publisher layout may have changed')
            dated = [parse_date(row[2]) for row in rows]
            valid_dates = [d.astimezone(JST).date() for d in dated if d and d <= now]
            diagnostic['latest_index_publication'] = max(valid_dates).isoformat() if valid_dates else None
            diagnostic['recent_index_rows'] = sum(
                0 <= (now.astimezone(JST).date() - d).days <= 4 for d in valid_dates)
            items = []
            for title, url, raw_date, excerpt in rows:
                item = index_item(title, url, raw_date, excerpt, company=company, source=source, index_url=index_url, now=now)
                if item:
                    items.append(item)
            diagnostic.update(status='ok', accepted=len(items), recent_5_days=sum(
                0 <= (now.astimezone(JST).date() - parse_date(it['date']).date()).days <= 4 for it in items))
            return items, diagnostic
        except Exception as exc:
            diagnostic.update(status='error', error=str(exc))
            return [], diagnostic

    results = list(ThreadPoolExecutor(max_workers=6).map(fetch, sources))
    return [item for items, _ in results for item in items], [d for _, d in results]
