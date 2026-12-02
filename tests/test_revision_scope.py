"""发布改稿生效范围的六幕回归（任务叙述对应测试）。

覆盖：
1. 检索接口核对已生效修订（release / live_release / row_version）；
2. 两份从同一旧版起笔、互不重叠的并发改稿都生效（自动变基合并）；
3. 已下架批次即使查旧目录 revision 也开不出新核验单；
4. 发布回执丢失后同一稿重试只生效一次（跨进程回放）；
5. 厂标别名改指等级后，迟到补货稿仍用别名登记旧等级被识别；
6. 系统逐行裁定生效范围：同稿安全批次生效、冲突批次扣下留痕。
"""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from threading import Thread
import json
from tempfile import TemporaryDirectory
from pathlib import Path

from tests.fixtures_local import CatalogCase
from timber_grades.contracts import Rejected
from timber_grades.portal import PlywoodGradeDesk
from timber_grades.scope_demo import run_scope_demo
from timber_grades.server import Credentials, make_server


def board_row(case, row_id, cue, caption, **overrides):
    """以初始目录的合格行 birch-panel-b 为模板构造一个新批次行。"""
    row = dict(case.first)
    row.update({
        'id': row_id,
        'grade_caption': caption,
        'plywood_grade_terms': ['birch plywood', cue],
        'plywood_grade_group': 'scope-series',
    })
    row.update(overrides)
    return row


class TestEffectiveRevisionsVisible(CatalogCase):
    def test_resolve_reports_which_revisions_are_live(self):
        # 幕 1：发布改稿后，质检员从等级检索接口核对修订生效位置。
        changed = self.first | {
            'grade_caption': 'Birch Plywood · 室内 B 级桦木板（修订版）',
            'plywood_grade_terms': ['birch plywood', 'birhc plywood', 'rev-cue-b1'],
        }
        receipt = self.amend_panel(operation_id='rev-check', upsert=[changed])
        self.assertEqual(receipt['revision'], 2)

        current = self.perform(request_id='rev-check-current')
        self.assertEqual((current['release'], current['live_release']), (2, 2))
        item_b = next(item for item in current['items'] if item['material_grade'] == 'birch-panel-b')
        self.assertEqual(item_b['row_version'], 2)
        self.assertEqual(current['last_rule_release'], 2)
        # 未改动的同行窗口记录仍指向旧行版本，并被显式列为未变更键。
        self.assertIn('birch-panel-bb', current['unchanged_panel_keys'])
        self.assertNotIn('birch-panel-b', current['unchanged_panel_keys'])

        historical = self.perform(panel_edition_id=1, request_id='rev-check-old')
        self.assertEqual(historical['release'], 1)
        old_item_b = next(item for item in historical['items']
                          if item['material_grade'] == 'birch-panel-b')
        self.assertEqual(old_item_b['row_version'], 1)
        self.assertEqual(historical['last_rule_release'], 1)


class TestConcurrentDisjointDraftsMerge(CatalogCase):
    def test_two_disjoint_drafts_from_same_base_both_take_effect(self):
        # 幕 2：两份并发改稿都从 revision 1 起笔，改的是不同批次行，
        # 互不影响——第二份应自动变基并同样生效，而不是 stale-base。
        row_a = board_row(self, 'scope-cue-a', 'scope-cue-alpha-01', 'Scope Alpha Board')
        row_b = board_row(self, 'scope-cue-b', 'scope-cue-beta-02', 'Scope Beta Board')

        def publish(name, row):
            try:
                receipt = self.amend_panel(operation_id=name, upsert=[row])
                return {'ok': True, 'revision': receipt['revision'], 'rebased': receipt['rebased']}
            except Rejected as error:
                return {'ok': False, 'code': error.code}

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda pair: publish(*pair),
                                     [('scope-concurrent-a', row_a), ('scope-concurrent-b', row_b)]))
        self.assertTrue(all(outcome['ok'] for outcome in outcomes), outcomes)
        self.assertEqual(sorted(outcome['revision'] for outcome in outcomes), [2, 3])
        self.assertTrue(any(outcome['rebased'] for outcome in outcomes), outcomes)

        snapshot = self.portal.panel_registry.panel_snapshot()
        keys = {record['id'] for record in snapshot.plywood_grade_records}
        self.assertIn('scope-cue-a', keys)
        self.assertIn('scope-cue-b', keys)
        self.assertIn('scope-cue-alpha-01', snapshot.postings)
        self.assertIn('scope-cue-beta-02', snapshot.postings)

        query_a = self.perform(panel_query_value='scope-cue-alpha-01', request_id='concurrent-query-a')
        query_b = self.perform(panel_query_value='scope-cue-beta-02', request_id='concurrent-query-b')
        self.assertEqual([item['material_grade'] for item in query_a['items']], ['scope-cue-a'])
        self.assertEqual([item['material_grade'] for item in query_b['items']], ['scope-cue-b'])

    def test_overlapping_concurrent_drafts_still_conflict(self):
        # 同一设置键被两份同旧版稿改成不同值，属于相互影响，仍需拒绝。
        def write(name):
            try:
                return self.amend_panel(operation_id=name,
                                        settings={'revision_writer': name})['revision']
            except Rejected as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            observed = set(pool.map(write, ('conflict-a', 'conflict-b')))
        self.assertEqual(observed, {2, 'stale-base'})


class TestDelistedBatchBlocksHistoricalReceipt(CatalogCase):
    def test_removed_batch_cannot_be_issued_from_old_revision(self):
        # 幕 3：birch-panel-b 被下架后，旧目录 revision=1 仍可读，
        # 但针对它的新核验单必须开不出来。
        key = self.first['id']
        before = self.perform(request_id='before-delist')
        self.assertIn(key, [item['material_grade'] for item in before['items']])

        receipt = self.amend_panel(operation_id='delist-batch', remove=[key])
        self.assertEqual(receipt['revision'], 2)

        old_catalog = self.portal.panel_registry.panel_snapshot(1)
        self.assertIn(key, {record['id'] for record in old_catalog.plywood_grade_records})
        current_catalog = self.portal.panel_registry.panel_snapshot()
        self.assertNotIn(key, {record['id'] for record in current_catalog.plywood_grade_records})

        historical = self.perform(panel_edition_id=1, request_id='historical-after-delist')
        self.assertEqual(historical['release'], 1)
        self.assertEqual(historical['live_release'], 2)
        item_keys = [item['material_grade'] for item in historical['items']]
        self.assertNotIn(key, item_keys)
        self.assertEqual(historical['reasons'].get('delisted-lot'), 1)

        current = self.perform(request_id='current-after-delist')
        self.assertNotIn(key, [item['material_grade'] for item in current['items']])

    def test_permanently_banned_batch_is_masked_everywhere(self):
        key = 'birch-laminate'
        self.amend_panel(operation_id='ban-laminate', ban=[key])
        historical = self.perform(panel_edition_id=1, request_id='historical-after-ban')
        self.assertNotIn(key, [item['material_grade'] for item in historical['items']])


class TestLostReceiptRetryOnce(CatalogCase):
    def test_same_draft_retry_after_lost_receipt_applies_once(self):
        # 幕 4：回执丢失后用同一 operation_id 重试，只生效一次；
        # 换一个新进程打开同一数据目录也只能回放同一张回执。
        row = board_row(self, 'scope-retry-once', 'scope-retry-cue-03', 'Scope Retry Board')
        body = {'base': 1, 'operation_id': 'receipt-lost-draft', 'upsert': [row]}

        first = self.portal.panel_registry.publish(body)
        retried = self.portal.panel_registry.publish(dict(body))
        self.assertEqual(first, retried)
        self.assertEqual(self.portal.panel_registry.current_panel(), 2)

        reopened = PlywoodGradeDesk(self.path).panel_registry.publish(dict(body))
        self.assertEqual(reopened, first)
        self.assertEqual(self.portal.panel_registry.current_panel(), 2)

        with self.portal.panel_registry.chain.open_panel_transaction() as db:
            applied = db.execute(
                "SELECT COUNT(*) FROM applied WHERE operation='receipt-lost-draft'").fetchone()[0]
            postings = db.execute(
                'SELECT COUNT(*) FROM revisions_by_key WHERE object_key=?',
                ('scope-retry-once',)).fetchone()[0]
        self.assertEqual(applied, 1)
        self.assertEqual(postings, 1)

    def test_same_operation_id_with_different_body_is_rejected(self):
        self.amend_panel(operation_id='token-reuse', settings={'review_note': 'first'})
        with self.assertRaises(Rejected) as fault:
            self.portal.panel_registry.publish(
                {'base': 1, 'operation_id': 'token-reuse', 'settings': {'review_note': 'second'}})
        self.assertEqual(fault.exception.code, 'operation-id-in-use')


class TestAliasDriftAdjudicatesDraftScope(CatalogCase):
    def _publish_alias_registry(self, operation_id, base, target):
        old_row = board_row(self, 'scope-mill-old', 'scope-mill-old-cue', 'Scope Mill Old Grade')
        new_row = board_row(self, 'scope-mill-new', 'scope-mill-new-cue', 'Scope Mill New Grade')
        return self.portal.panel_registry.publish({
            'base': base,
            'operation_id': operation_id,
            'settings': {'mill_grade_aliases': {'XB-7': target}},
            'upsert': [old_row, new_row],
        })

    def test_repointed_alias_stale_replenishment_is_partially_published(self):
        # 幕 5+6：别名 XB-7 先指向旧等级，改稿后指向新等级；后到的补货稿
        # 从旧版起笔，其中一个批次仍用 XB-7 登记旧等级。系统裁定：
        # 同稿两个安全批次生效，冲突批次扣下留痕，整稿不退回。
        initial = self._publish_alias_registry('alias-initial', 1, 'scope-mill-old')
        self.assertEqual(initial['revision'], 2)
        repoint = self.portal.panel_registry.publish({
            'base': 2,
            'operation_id': 'alias-repoint',
            'settings': {'mill_grade_aliases': {'XB-7': 'scope-mill-new'}},
        })
        self.assertEqual(repoint['revision'], 3)

        good_one = board_row(self, 'scope-replenish-good-1', 'scope-replenish-good-cue-1',
                             'Scope Replenish Good One')
        good_two = board_row(self, 'scope-replenish-good-2', 'scope-replenish-good-cue-2',
                             'Scope Replenish Good Two')
        stale = board_row(self, 'scope-replenish-stale', 'scope-replenish-stale-cue',
                          'Scope Replenish Stale Label', mill_alias='XB-7',
                          grade_ref='scope-mill-old')
        replenish_body = {
            'base': 2,  # 补货稿从别名仍指旧等级的版本起笔
            'operation_id': 'replenish-stale',
            'upsert': [good_one, good_two, stale],
        }
        verdict = self.portal.panel_registry.publish(replenish_body)

        self.assertEqual(verdict['revision'], 4)
        self.assertTrue(verdict['rebased'])
        self.assertEqual(verdict['base'], 2)
        self.assertEqual(verdict['upserted'], 2)
        self.assertEqual(verdict['held'], 1)
        self.assertEqual(verdict['accepted_rows'],
                         ['scope-replenish-good-1', 'scope-replenish-good-2'])
        self.assertEqual(len(verdict['held_rows']), 1)
        held = verdict['held_rows'][0]
        self.assertEqual(held['id'], 'scope-replenish-stale')
        self.assertEqual(held['code'], 'mill-alias-target-drift')
        self.assertEqual(held['alias_target'], 'scope-mill-new')
        self.assertEqual(held['registered_grade'], 'scope-mill-old')

        snapshot = self.portal.panel_registry.panel_snapshot()
        live_keys = {record['id'] for record in snapshot.plywood_grade_records}
        self.assertIn('scope-replenish-good-1', live_keys)
        self.assertIn('scope-replenish-good-2', live_keys)
        self.assertNotIn('scope-replenish-stale', live_keys)
        self.assertIn('scope-mill-old', live_keys)
        self.assertIn('scope-mill-new', live_keys)

        with self.portal.panel_registry.chain.open_panel_transaction() as db:
            decisions = db.execute(
                'SELECT object_key, decision, code FROM publication_decisions '
                "WHERE operation='replenish-stale'").fetchall()
        self.assertEqual(decisions, [('scope-replenish-stale', 'held', 'mill-alias-target-drift')])

        # 回执丢失重试：同一裁定只生效一次。
        retry = self.portal.panel_registry.publish(dict(replenish_body))
        self.assertEqual(retry, verdict)
        self.assertEqual(self.portal.panel_registry.current_panel(), 4)
        with self.portal.panel_registry.chain.open_panel_transaction() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM publication_decisions WHERE operation='replenish-stale'").fetchone()[0], 1)

        # 采购拿料签 XB-7 做当前检索：只查到改指后的新等级并出核验条目。
        label_now = self.perform(panel_query_value='XB-7', request_id='mill-label-current')
        self.assertEqual(label_now['state'], 'grade-verified')
        self.assertEqual([item['material_grade'] for item in label_now['items']], ['scope-mill-new'])
        self.assertEqual(label_now['mill_alias_resolution']['grade_id'], 'scope-mill-new')
        self.assertEqual(label_now['mill_alias_resolution']['status'], 'resolved')

        # 查别名仍指旧等级的历史版本时，保留当时的绑定用于审计。
        label_old = self.perform(panel_edition_id=2, panel_query_value='XB-7',
                                 request_id='mill-label-historical')
        self.assertEqual(label_old['release'], 2)
        self.assertEqual([item['material_grade'] for item in label_old['items']], ['scope-mill-old'])
        self.assertEqual(label_old['mill_alias_resolution']['grade_id'], 'scope-mill-old')

    def test_unregistered_mill_alias_row_is_held_but_other_rows_publish(self):
        good = board_row(self, 'scope-alias-good', 'scope-alias-good-cue', 'Scope Alias Good')
        unknown = board_row(self, 'scope-alias-unknown', 'scope-alias-unknown-cue',
                            'Scope Alias Unknown', mill_alias='XB-9')
        verdict = self.portal.panel_registry.publish({
            'base': 1,
            'operation_id': 'alias-unknown-draft',
            'settings': {'mill_grade_aliases': {'XB-7': 'scope-mill-new'}},
            'upsert': [good, unknown],
        })
        self.assertEqual(verdict['upserted'], 1)
        self.assertEqual(verdict['held'], 1)
        self.assertEqual(verdict['held_rows'][0]['code'], 'mill-alias-unregistered')
        live_keys = {record['id'] for record in self.portal.panel_registry.panel_snapshot().plywood_grade_records}
        self.assertIn('scope-alias-good', live_keys)
        self.assertNotIn('scope-alias-unknown', live_keys)

    def test_malformed_mill_alias_registry_rejects_whole_settings(self):
        with self.assertRaises(Rejected) as fault:
            self.amend_panel(operation_id='bad-mill-aliases',
                              settings={'mill_grade_aliases': {'XB-7': 'not a grade id!'}})
        self.assertEqual(fault.exception.code, 'invalid-mill-alias-target')
        self.assertEqual(self.portal.panel_registry.current_panel(), 1)


class TestScopeDemoScenarioRuns(CatalogCase):
    def test_scope_demo_report_covers_every_beat(self):
        with TemporaryDirectory(prefix='timber-scope-test-') as folder:
            report = run_scope_demo(Path(folder))
        self.assertEqual(report['seed_revision'], 1)
        concurrent = report['beat2_concurrent_disjoint']
        self.assertTrue(all(item['ok'] for item in concurrent))
        self.assertEqual(report['beat3_delisted']['historical_query']['reasons'].get('delisted-lot'), 1)
        self.assertTrue(report['beat3_delisted']['old_catalog_still_contains_batch'])
        self.assertTrue(report['beat4_idempotent_retry']['retry_identical'])
        adjudication = report['beat6_scope_adjudication']['receipt']
        self.assertEqual(adjudication['held_rows'][0]['code'], 'mill-alias-target-drift')
        self.assertEqual(report['beat6_scope_adjudication']['current_label_query']['items'][0]['material_grade'],
                         'scope-mill-new')


class TestLedgerHttpEndpoint(CatalogCase):
    def setUp(self):
        super().setUp()
        authority = Credentials('ledger-admin-key', ())
        self.http = make_server(self.portal, credentials=authority)
        thread = Thread(target=self.http.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.origin = f'http://127.0.0.1:{self.http.server_port}'

    def get(self, path):
        connection = HTTPConnection('127.0.0.1', self.http.server_port, timeout=3)
        self.addCleanup(connection.close)
        connection.request('GET', path)
        response = connection.getresponse()
        body = json.load(response)
        return response.status, body

    def test_ledger_lists_seed_and_new_receipts(self):
        status, ledger = self.get('/api/releases')
        self.assertEqual(status, 200)
        self.assertEqual([row['revision'] for row in ledger], [0, 1])
        self.assertEqual(ledger[1]['operation_id'], 'initial-catalog')

        self.portal.panel_registry.publish(
            {'base': 1, 'operation_id': 'http-ledger-draft', 'settings': {'review_note': 'ledger check'}})
        status, ledger = self.get('/api/releases')
        self.assertEqual(status, 200)
        latest = ledger[-1]
        self.assertEqual(latest['revision'], 2)
        self.assertEqual(latest['operation_id'], 'http-ledger-draft')
        self.assertEqual(latest['receipt']['upserted'], 0)
        self.assertEqual(latest['receipt']['held'], 0)
        self.assertEqual(latest['receipt']['accepted_rows'], [])
