"""Free, publication-based discovery. No model calls and no publication rights."""
from collections import Counter
from datetime import date, timedelta, timezone
import html
import re
import time
import unicodedata

import requests
from bs4 import BeautifulSoup

from news_dates import JST

# Search overlapping windows: recent documents can arrive late in the index.
# Only the 5-day queue is eligible for the daily review. The rest is diagnostic.
WATCH_DAYS = 30
DAILY_DAYS = 5
QUERIES = {
    'recent': 'q=("absorbent article" OR "wet wipe" OR "tissue paper" OR "diaper manufacturing" OR "palletizer" OR "paper diaper")&country=JP,WO,US,EP,CN',
    'jp_applicants': 'assignee=ユニ・チャーム株式会社,大王製紙株式会社,日本製紙クレシア株式会社,花王株式会社,株式会社瑞光,王子ネピア株式会社&country=JP',
    'manufacturers': 'assignee=Unicharm,Kao+Corporation,Daio+Paper,Zuiko,Nippon+Paper,Oji+Holdings',
    'jp_classes': 'q=(A61F13/49 OR A61F13/15 OR A47K10/16 OR A47K10/20 OR B65B25/14)&country=JP',
    'converting': 'q=("diaper machine" OR "tissue converting" OR "wet wipe" OR "吸収性物品の製造" OR "家庭用薄葉紙" OR "衛生用紙" OR "おむつ")&country=JP,WO,US,EP,CN',
    'hygiene': 'q=("absorbent article" OR "paper diaper" OR "wet wipes" OR "tissue paper")&country=JP,WO,US,EP,CN',
}
COMPANY = re.compile(
    r'株式会社|有限会社|股份|有限公司|有限责任|有限責任|주식회사|'
    r'\b(?:corp(?:oration)?|inc(?:orporated)?|co|company|ltd|limited|llc|gmbh|srl|spa|plc|ag|ab|bv|nv|oyj?|kk)\b|'
    r'unicharm|zuiko|kimberly.clark|procter.{1,8}gamble|essity|王子製紙|ユニ.チャーム|大王製紙', re.I)
ACADEMIC = re.compile(r'大学|大學|学校法人|研究機構|科学院|university|universit[äé]|college|institute of technology', re.I)
SUBJECT = re.compile(
    r'吸収性(?:物品|製品|シート)|紙おむつ|おむつ|生理用|失禁|家庭用薄葉紙|衛生用紙|ティシュ|ティッシュ|'
    r'ウ[エェ]ット(?:ワイプ|シート|ティ)|トイレットペーパー|纸尿|纸巾|湿巾|卫生巾|吸收性物品|'
    r'\b(?:absorbent (?:article|product|core|pad)|diaper|sanitary (?:napkin|pad)|incontinen|'
    r'wet (?:wipe|tissue)|tissue (?:paper|product|converting|machine)|toilet (?:paper|tissue|roll)|'
    r'nonwoven (?:fabric|sheet|web)|spunlace|palleti[sz](?:er|ing)|case packer|'
    r'flow wrapping machine)|パレタイザ|ピロー包装機|码垛机', re.I)
NOISE = re.compile(r'weed control|pest control|pet toilet|animal litter|swim diaper|除草|ペット用|動物用|宠物', re.I)
PUBLICATION = re.compile(r'(?:JP|US|EP|WO|CN)\d{6,12}A[12]?')
ALIASES = {
    'unicharm': ('ユニチャーム', 'unicharm', '尤妮佳', '尤妮佳股份有限公司'),
    'kao': ('花王', 'kao'),
    'daio': ('大王製紙', 'daiopaper'),
    'crecia': ('日本製紙クレシア', 'nipponpapercrecia'),
    'nippon': ('日本製紙', 'nipponpaperindustries'),
    'oji': ('王子ホールディングス', 'ojiholdings'),
    'nepia': ('王子ネピア', 'ojinepia'),
    'zuiko': ('瑞光', 'zuiko'),
    'livedo': ('リブドゥコーポレーション', 'livedo'),
    'pg': ('procterandgamble', 'プロクターアンドギャンブル', 'theproctergamblecompany'),
    'kc': ('kimberlyclark', 'キンバリークラーク'),
}
TRACKED_NAMES = {
    'unicharm': 'ユニ・チャーム', 'kao': '花王', 'daio': '大王製紙',
    'crecia': '日本製紙クレシア', 'nippon': '日本製紙', 'oji': '王子ホールディングス',
    'nepia': '王子ネピア', 'zuiko': '瑞光', 'livedo': 'リブドゥコーポレーション',
    'pg': 'P&G', 'kc': 'キンバリー・クラーク',
}


def text(value):
    return ' '.join(html.unescape(re.sub(r'<[^>]+>', '', value or '')).split())


def company_key(value):
    name = re.sub(r'[\W_]+', '', unicodedata.normalize('NFKC', value).casefold())
    name = re.sub(r'株式会社|有限会社|(?:corporation|incorporated|coltd|gmbh|corp|inc|ltd|llc|co)$', '', name)
    return next((key for key, aliases in ALIASES.items() if name in aliases), name)


def applicant_counts(report):
    """Group publication numbers for review, retaining the actual assignee on each hit."""
    counts = {}
    for bucket in ('confirmed', 'pending', 'watch_only'):
        for row in report[bucket]:
            key = company_key(row['company'])
            label = TRACKED_NAMES.get(key, row['company'])
            counts.setdefault(label, dict(confirmed=0, pending=0, watch_only=0))[bucket] += 1
    return counts


def publication_rows(payload):
    for cluster in payload['results']['cluster']:
        for hit in cluster.get('result', []):
            if hit.get('patent'):
                yield hit['patent']


def screen(hit, today):
    number = text(hit.get('publication_number'))
    if not PUBLICATION.fullmatch(number):
        return None, 'grant_correction_or_other'
    try:
        day = date.fromisoformat(hit.get('publication_date') or '')
    except (ValueError, TypeError):
        return None, 'missing_publication_date'
    age = (today - day).days
    if not 0 <= age < WATCH_DAYS:
        return None, 'outside_watch'
    applicant = text(hit.get('assignee'))
    if not COMPANY.search(applicant) or ACADEMIC.search(applicant):
        return None, 'noncorporate_or_mixed'
    title, snippet = text(hit.get('title')), text(hit.get('snippet'))
    if not title or NOISE.search(title) or not SUBJECT.search(title + ' ' + snippet[:220]):
        return None, 'outside_subject'
    lang = 'ja' if number.startswith('JP') else 'en'
    record = dict(publication_number=number, company=applicant, title=title, date=day.isoformat(),
                  application_date=hit.get('filing_date'), summary=snippet[:1500],
                  url=f'https://patents.google.com/patent/{number}/{lang}')
    return record, 'daily' if age < DAILY_DAYS else 'watch_only'


def confirm(record, content):
    """Cross-check the publication page, never a search snippet or grant date."""
    soup = BeautifulSoup(content, 'html.parser')

    def value(key):
        node = soup.select_one(f'[itemprop="{key}"]')
        return node.get_text(' ', strip=True) if node else ''

    if value('publicationNumber') != record['publication_number'] or value('publicationDate') != record['date']:
        return None, 'number_or_date_conflict'
    owners = [n.get_text(' ', strip=True) for n in soup.select('dd[itemprop="assigneeOriginal"]')]
    if (not owners or any(ACADEMIC.search(o) for o in owners)
            or company_key(record['company']) not in {company_key(o) for o in owners}):
        return None, 'applicant_unconfirmed'
    filing = value('filingDate')
    try:
        if date.fromisoformat(filing) > date.fromisoformat(record['date']):
            return None, 'filing_conflict'
    except ValueError:
        return None, 'filing_unconfirmed'
    if record.get('application_date') and filing != record['application_date']:
        return None, 'filing_conflict'
    family = soup.select_one('section[itemprop="family"] h2')
    match = re.fullmatch(r'ID\s*=\s*(\d+)', family.get_text(strip=True)) if family else None
    body = value('abstract')
    if not match or not value('applicationNumber') or len(body) < 60:
        return None, 'missing_family_application_or_abstract'
    if not SUBJECT.search(value('title') + ' ' + body[:450]):
        return None, 'subject_unconfirmed'
    relatives = {n.get_text(strip=True) for n in soup.select(
        'section[itemprop="family"] [itemprop="representativePublication"]')}
    return dict(record, application_date=filing, application_number=value('applicationNumber'),
                family_id=match[1], family_publications=sorted(relatives), original_applicants=owners,
                summary=body[:1800]), 'confirmed'


def collect(*, now, existing, limit, session=None, pause=time.sleep):
    today = now.astimezone(JST).date()
    client = session or requests.Session()
    headers = {'User-Agent': 'industry-report/3.0'}
    seen = {r.get('publication_number') or r.get('patent_number') for r in existing} - {None, ''}
    families = {str(r['family_id']) for r in existing if r.get('family_id')}
    health = dict(queries={}, errors=[], watch_only=[], pending=[], confirmed=[], issue_date=today.isoformat())
    counts, candidates = Counter(), {}
    blocked = False
    for key, query in QUERIES.items():
        # The search endpoint may include the lower bound. Always recheck locally.
        lookback = {'recent': DAILY_DAYS, 'hygiene': 14}.get(key, WATCH_DAYS)
        start = today - timedelta(days=lookback)
        stop = today + timedelta(days=1)
        query += f'&after=publication:{start:%Y%m%d}&before=publication:{stop:%Y%m%d}&sort=new&num=100'
        info = health['queries'][key] = {'rows': 0}
        try:
            if len(health['queries']) > 1:
                pause(1)
            response = client.get('https://patents.google.com/xhr/query', params={'url': query, 'exp': ''},
                                  headers=headers, timeout=15)
            blocked = response.status_code in (403, 429, 503)
            response.raise_for_status()
            payload = response.json()
            rows = list(publication_rows(payload))
            total = payload['results'].get('total_num_results')
            truncated = len(rows) >= 100 or (str(total).isdigit() and int(total) > len(rows))
            info.update(rows=len(rows), total=total, limit_reached=truncated,
                        latest=max((r.get('publication_date') or '' for r in rows), default=None))
            for hit in rows:
                record, reason = screen(hit, today)
                if not record:
                    counts[reason] += 1
                    continue
                number = record['publication_number']
                if number in seen or number in candidates:
                    counts['already_known' if number in seen else 'duplicate_hit'] += 1
                    continue
                record['query'] = key
                candidates[number] = (record, reason)
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            health['errors'].append(f'{key}: {exc}')
            if blocked:
                break

    result = []
    queue = sorted(candidates.values(), key=lambda x: (
        x[0]['publication_number'].startswith('JP'), company_key(x[0]['company']) in ALIASES,
        x[0]['date']), reverse=True)
    checked = 0
    for record, group in queue:
        if group == 'watch_only':
            health['watch_only'].append(record)
            continue
        if blocked or checked >= limit:
            health['pending'].append(dict(record, reason='rate_limited' if blocked else 'detail_budget'))
            continue
        checked += 1
        try:
            pause(1)
            response = client.get(record['url'], headers=headers, timeout=15)
            blocked = response.status_code in (403, 429, 503)
            response.raise_for_status()
            verified, reason = confirm(record, response.content)
        except (requests.RequestException, ValueError) as exc:
            health['errors'].append(f"{record['publication_number']}: {exc}")
            verified, reason = None, 'detail_unavailable'
        if not verified:
            health['pending'].append(dict(record, reason=reason))
            continue
        if verified['family_id'] in families or seen.intersection(verified['family_publications']):
            health['pending'].append(dict(verified, reason='family_already_seen'))
            continue
        families.add(verified['family_id'])
        seen.add(verified['publication_number'])
        health['confirmed'].append(verified)
        result.append(dict(verified, patent_number=verified['publication_number'],
                           published_at=verified['date'] + 'T00:00:00Z',
                           collected_at=now.astimezone(timezone.utc).isoformat(),
                           category_id='⑦', category_name='企業特許', info_type='特許',
                           is_academic=False, permanent_record=True, free_review_only=True,
                           source_name='Google Patents', confidence='高', fulltext_status='excerpt_extracted',
                           quality_flags=['patent_review_required'], discovery_provider='Google Patents direct'))
    health.update(excluded=dict(counts), unique_screened=len(queue), details_checked=checked,
                  by_applicant=applicant_counts(health),
                  complete=len(health['queries']) == len(QUERIES) and not health['errors']
                  and not any(q.get('limit_reached') for q in health['queries'].values())
                  and not any(r['reason'] != 'family_already_seen' for r in health['pending']))
    return result, health
