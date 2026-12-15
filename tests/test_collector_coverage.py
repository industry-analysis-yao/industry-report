import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import company_patents as patents
import fetch_news as fetch
import generate_dashboard as dashboard
from official_sources import index_item, parse_index

NOW = datetime(2026, 12, 15, 10, tzinfo=timezone.utc)


def hit(number='JP2026123456A', **fields):
    return dict(dict(publication_number=number, publication_date='2026-12-11',
                     title='Absorbent article', assignee='ユニ・チャーム株式会社',
                     filing_date='2025-06-01'), **fields)


def detail(number='JP2026123456A'):
    return f"""
      <dd itemprop="publicationNumber">{number}</dd>
      <dd itemprop="applicationNumber">JP2025123456</dd>
      <dd itemprop="assigneeOriginal">Unicharm Corp</dd>
      <time itemprop="filingDate">2025-06-01</time>
      <time itemprop="publicationDate">2026-12-11</time>
      <section itemprop="family"><h2>ID=990123</h2></section>
      <span itemprop="title">吸収性物品</span>
      <div itemprop="abstract">{'着用者の肌に接する表面シートを用いた吸収性物品。' * 4}</div>"""


class CorporatePatents(unittest.TestCase):
    def test_applicant_report_keeps_older_publications_separate(self):
        report = dict(confirmed=[dict(company='Unicharm Corporation')],
                      pending=[dict(company='ユニ・チャーム株式会社')],
                      watch_only=[dict(company='尤妮佳股份有限公司'), dict(company='株式会社瑞光')])
        counts = patents.applicant_counts(report)
        self.assertEqual(counts['ユニ・チャーム'], dict(confirmed=1, pending=1, watch_only=1))
        self.assertEqual(counts['瑞光'], dict(confirmed=0, pending=0, watch_only=1))
        self.assertNotEqual(patents.company_key('日本製紙株式会社'), patents.company_key('日本製紙クレシア株式会社'))

    def test_partial_query_results_do_not_mean_complete_coverage(self):
        response = Mock(status_code=200)
        response.json.return_value = {'results': {'total_num_results': '3', 'cluster': []}}
        client = Mock()
        client.get.return_value = response
        with patch.dict(patents.QUERIES, {'test': 'q=sample'}, clear=True):
            _, report = patents.collect(now=NOW, existing=[], limit=5, session=client, pause=Mock())
        self.assertFalse(report['complete'])
        self.assertTrue(report['queries']['test']['limit_reached'])

    def test_publication_window_applicant_and_subject(self):
        for data, expected in [
            (hit(), 'daily'),
            (hit(publication_date='2026-12-10'), 'watch_only'),
            (hit(publication_date='2026-12-16'), 'outside_watch'),
            (hit(publication_date='', filing_date='2026-12-15'), 'missing_publication_date'),
            (hit('JP7654321B2'), 'grant_correction_or_other'),
            (hit('JP2026123456A5'), 'grant_correction_or_other'),
            (hit(assignee='国立大学法人大阪大学'), 'noncorporate_or_mixed'),
            (hit(assignee=''), 'noncorporate_or_mixed'),
            (hit(title='Weed control', snippet='tissue paper'), 'outside_subject'),
        ]:
            self.assertEqual(patents.screen(data, NOW.date())[1], expected)

    def test_detail_must_match_number_date_original_applicant_and_family(self):
        row, _ = patents.screen(hit(), NOW.date())
        for bad in [detail('JP2026123457A'), detail().replace('12-11', '12-12'),
                    detail().replace('Unicharm Corp', 'Another Inc'),
                    detail().replace('ID=990123', ''), detail().replace('2025-06', '2025-07')]:
            self.assertIsNone(patents.confirm(row, bad)[0])
        self.assertEqual(patents.confirm(row, detail())[0]['family_id'], '990123')

    def test_number_dedup_then_family_dedup(self):
        other = 'JP2026123457A'
        rows = [hit(), hit(other), hit(), hit('JP2026123458A', publication_date='2026-12-10')]
        response = Mock(status_code=200)
        response.json.return_value = {'results': {'cluster': [{'result': [{'patent': x} for x in rows]}]}}
        client = Mock()
        client.get.side_effect = [response, Mock(status_code=200, content=detail()),
                                  Mock(status_code=200, content=detail(other))]
        with patch.dict(patents.QUERIES, {'test': 'q=sample'}, clear=True):
            confirmed, report = patents.collect(now=NOW, existing=[], limit=5, session=client, pause=Mock())
        self.assertEqual(len(confirmed), 1)
        self.assertEqual(report['pending'][0]['reason'], 'family_already_seen')
        self.assertEqual(len(report['watch_only']), 1)
        self.assertEqual(report['details_checked'], 2)
        self.assertEqual(len(fetch.deduplicate([confirmed[0], dict(confirmed[0],
            url='https://test.example/b', patent_number=other)])), 2)
        legacy = dict(confirmed[0], fingerprint='same-title')
        self.assertEqual(len(fetch.deduplicate([dict(legacy, patent_number=other,
            url='https://test.example/b')], existing=[legacy])), 1)
        self.assertFalse(fetch.deduplicate([dict(confirmed[0], url='https://test.example/en')], existing=[legacy]))

    def test_rate_limit_stops_requests_without_promoting_hits(self):
        response = Mock(status_code=503)
        response.raise_for_status.side_effect = patents.requests.HTTPError('503')
        client = Mock()
        client.get.return_value = response
        confirmed, report = patents.collect(now=NOW, existing=[], limit=5, session=client, pause=Mock())
        self.assertFalse(confirmed)
        self.assertFalse(report['complete'])
        self.assertEqual(client.get.call_count, 1)


class PublisherCoverage(unittest.TestCase):
    def test_syndication_and_progress(self):
        def same(a, b, lead=''):
            return dashboard.same_news_story(
                dict(title=a, url='https://first.example/a', date='2026-12-14', source_excerpt=lead),
                dict(title=b, url='https://second.example/b', date='2026-12-15'))

        self.assertTrue(same('日本製紙、八代工場の代替で旭川工場が4年ぶりに新聞用紙を生産',
                             '日本製紙－続伸 旭川工場で新聞用紙生産 4年ぶりに再開＝日経'))
        self.assertTrue(same('サウジで家庭紙の合弁工場を計画、中国のAyla Paperなどが第1段階に2ラインを想定',
                             'SAMYCNCO and Ayla plan two tissue lines in Saudi Arabia',
                             'SAMYCNCOとAyla Paperは合弁工場の新設を計画している。'))
        start = 'ユニ・チャーム、ベトナムの新工場で紙おむつの生産を開始'
        self.assertTrue(same(start, 'Unicharm begins diaper production at new Vietnam factory'))
        self.assertFalse(same(start, 'ユニ・チャーム、ベトナムの紙おむつ新工場を着工'))
        self.assertFalse(same('日本製紙、旭川工場で新聞用紙の生産を再開',
                              '日本製紙、八代工場で新聞用紙の生産を再開'))

    def test_case_study_verified_from_body_and_remains_free(self):
        page = """<a class="m-list-news__link" href="/case">
          <time>2026.12.15</time><p class="m-list-news__text">製菓会社の導入事例公開</p></a>"""
        url = 'https://www.ishida.com/news/'
        row, = parse_index('ishida', page, url)
        article = index_item(*row, company='イシダ', source='ishida', index_url=url, now=NOW)
        with patch.object(fetch, 'fetch_article_details', return_value={
                'excerpt': '工場の縦ピロー包装機に充填制御を導入し包装フィルムの使用量を削減した。' * 4}):
            item = fetch.prepare_official_item(article)
        self.assertEqual(item['url'], 'https://www.ishida.com/case')
        self.assertEqual(dashboard.assign_daily_section(item), 'packaging')
        with patch.dict(os.environ, {'OPENROUTER_API_KEY': 'test', 'MAX_AI_ITEMS_PER_RUN': '80'}), \
                patch.object(dashboard, 'process_item_with_retry') as generate:
            ready, audit = dashboard.prepare_daily_candidates([item], [], NOW.date())
            self.assertEqual(len(ready), 1)
            self.assertEqual(audit['ai_calls_items'], 0)
            generate.assert_not_called()
        self.assertIsNotNone(dashboard.scope_reason(dict(item, source_excerpt='社員研修の紹介。' * 12)))

    def test_relocated_indexes(self):
        for site, body in [
            ('universal', '<sirius-card-article><time>December 14, 2026</time>'
             '<a class="card-article-link" href="/one"><h3>New palletizer</h3></a></sirius-card-article>'),
            ('valmet_all', '<tr class="listing-item"><td><time>Dec 14, 2026</time></td>'
             '<td><a href="/one">New pulp mill equipment</a></td></tr>'),
            ('showa', '<dl><dt>2026.12.14</dt><dd><a href="/one">ウェットシート新発売</a></dd>'
             '<dt>2026.12.15</dt><dd>リンクなし</dd></dl>'),
        ]:
            row, = parse_index(site, body, 'https://example.org/news/')
            self.assertEqual(row[1], 'https://example.org/one')
            self.assertEqual(fetch.datetime.fromisoformat(index_item(
                *row, source=site, company='Valmet', index_url='https://example.org/',
                now=NOW)['date']).day, 14)

    def test_archive_never_uses_model_even_with_key(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            old = dict(permanent_record=True, category_id='⑦', company='テスト', title='吸収性物品',
                       url='https://example.org/patent', date=NOW.date().isoformat(),
                       summary='資料' * 80, fulltext_status='excerpt_extracted')
            fetch.save_data(str(path/'news_data.json'), [], [old], [])
            with patch.dict(os.environ, {'OPENROUTER_API_KEY': 'test'}), \
                    patch.object(dashboard, 'process_item_with_retry') as paid:
                dashboard.main(folder, NOW.date())
                paid.assert_not_called()
            self.assertEqual(json.loads((path/'2026-12-15.json').read_text(encoding='utf8'))['items'], [])
