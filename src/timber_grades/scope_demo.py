"""六幕修订生效范围演练（供 ``python -m timber_grades scope-demo`` 使用）。

场景与任务叙述一一对应：

1. 发布改稿后，等级检索接口回报 release/live_release 与每行 row_version；
2. 两份从同一旧版起笔、互不重叠的并发改稿都生效（自动变基合并）；
3. 已下架批次即使指定旧目录 revision 也开不出新核验单；
4. 发布回执丢失后，同一稿用同一 operation_id 重试只生效一次；
5. 改稿把厂标别名 XB-7 的指向从旧等级改到新等级；
6. 后到的补货稿仍用 XB-7 登记旧等级——系统逐行裁定：同稿两个安全批次
   生效，冲突批次被扣下并留痕，采购按料签 XB-7 只查到新等级。
"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import tempfile

from .contracts import PlywoodGradeReader, decode
from .portal import PlywoodGradeDesk

SAMPLE = Path(__file__).resolve().parents[2] / 'sample_data' / 'field_catalog.json'
AS_OF = 1796100000
READER = PlywoodGradeReader(subject='scope-demo', roles=('public',))
BASE_ROW = decode(SAMPLE.read_text(encoding='utf-8'))['initial']['upsert'][0]


def board_row(base, row_id, cue, caption, **overrides):
    row = dict(base)
    row.update({
        'id': row_id,
        'grade_caption': caption,
        'plywood_grade_terms': ['birch plywood', cue],
        'plywood_grade_facets': ['birch plywood', 'accessible', 'walk-up'],
        'plywood_grade_group': 'scope-series',
        'mill_lot': 'field-log',
        'ply_class': 'timber_grades-office',
        'area': 'interior',
        'certified': True,
        'rating': 30,
        'measurement_unit': 'mpa',
        'profiles': ['interior-b'],
        'bend_grade_mpa': 24.0,
        'moisture_pct': 9.0,
        'sheet_gauge_mm': 18.0,
        'yard_wait_minutes': 34.0,
        'fixed_fee': 6,
        'usage_fee': 0.36,
        'commitment_days': 60,
        'default_walk_m': 145,
        'location': [125, 35],
        'plywood_grade_publisher': 'operations',
        'grade_status': 'open',
        'plywood_grade_live_from': 1796013600,
        'plywood_grade_live_until': 1796121600,
        'plan_cut_batch': 'readings-1',
        'plan_cut_updated_at': 1796099930,
        'samples': [
            {'at': 1796099760, 'received_at': 1796099768, 'schema': 1, 'value': 9},
            {'at': 1796100070, 'received_at': 1796100072, 'schema': 2, 'value': 3},
        ],
    })
    row.update(overrides)
    return row


def resolve(desk, query_text, request_id, revision=None):
    body = {
        'at': AS_OF, 'limit': 6, 'request_id': request_id, 'query': query_text,
        'options': {'grade': 'interior', 'minimum': 24, 'profile': 'interior-b'},
    }
    if revision is not None:
        body['revision'] = revision
    return desk.search(body, READER)


def summarize_result(result):
    return {
        'state': result.get('state'),
        'release': result.get('release'),
        'live_release': result.get('live_release'),
        'items': [{'material_grade': item['material_grade'], 'row_version': item['row_version']}
                  for item in result.get('items', [])],
        'reasons': result.get('reasons'),
        'mill_alias_resolution': result.get('mill_alias_resolution'),
    }


def run_scope_demo(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    desk = PlywoodGradeDesk(directory / 'catalog.sqlite')
    seed = desk.seed(SAMPLE)
    base_row = dict(BASE_ROW)

    report = {'seed_revision': seed['revision']}

    # 幕 1：检索接口核对生效版本与行版本。
    normal = resolve(desk, 'birhc plywood', 'scope-beat-1')
    report['beat1_effective_revisions'] = summarize_result(normal)

    # 幕 2：两份并发改稿都从 base=1 起笔，行域互不重叠。
    concurrent_bodies = [
        {'base': 1, 'operation_id': 'scope-concurrent-a',
         'upsert': [board_row(base_row, 'scope-cue-a', 'scope-cue-alpha-01', 'Scope Alpha Board')]},
        {'base': 1, 'operation_id': 'scope-concurrent-b',
         'upsert': [board_row(base_row, 'scope-cue-b', 'scope-cue-beta-02', 'Scope Beta Board')]},
    ]

    def publish_concurrent(body):
        try:
            return {'ok': True, 'receipt': desk.panel_registry.publish(body)}
        except Exception as error:  # noqa: BLE001 - 演练需要展示失败码
            return {'ok': False, 'code': getattr(error, 'code', type(error).__name__), 'message': str(error)}

    with ThreadPoolExecutor(max_workers=2) as pool:
        report['beat2_concurrent_disjoint'] = list(pool.map(publish_concurrent, concurrent_bodies))
    snapshot = desk.panel_registry.panel_snapshot()
    report['beat2_live_keys'] = sorted(row['id'] for row in snapshot.plywood_grade_records
                                       if row['id'].startswith('scope-cue-'))
    report['beat2_query_a'] = summarize_result(resolve(desk, 'scope-cue-alpha-01', 'scope-beat-2a'))
    report['beat2_query_b'] = summarize_result(resolve(desk, 'scope-cue-beta-02', 'scope-beat-2b'))

    # 幕 3：下架 birch-panel-b 后，查旧版 revision=1 也开不出它的新核验单。
    head = desk.panel_registry.current_panel()
    delist = desk.panel_registry.publish(
        {'base': head, 'operation_id': 'scope-delist-b', 'remove': ['birch-panel-b']})
    historical = resolve(desk, 'birhc plywood', 'scope-beat-3-hist', revision=1)
    old_snapshot_keys = {row['id'] for row in desk.panel_registry.panel_snapshot(1).plywood_grade_records}
    report['beat3_delisted'] = {
        'receipt_revision': delist['revision'],
        'historical_query': summarize_result(historical),
        'old_catalog_still_contains_batch': 'birch-panel-b' in old_snapshot_keys,
        'current_catalog_contains_batch':
            'birch-panel-b' in {row['id'] for row in desk.panel_registry.panel_snapshot().plywood_grade_records},
    }

    # 幕 4：回执丢失，同一稿重试只生效一次。
    retry_body = {'base': desk.panel_registry.current_panel(), 'operation_id': 'scope-lost-receipt',
                  'upsert': [board_row(base_row, 'scope-retry-once', 'scope-retry-cue-03', 'Scope Retry Board')]}
    first_receipt = desk.panel_registry.publish(retry_body)
    retry_receipt = desk.panel_registry.publish(dict(retry_body))
    with desk.panel_registry.chain.open_panel_transaction() as store:
        applied_once = store.execute(
            "SELECT COUNT(*) FROM applied WHERE operation='scope-lost-receipt'").fetchone()[0]
    report['beat4_idempotent_retry'] = {
        'first_revision': first_receipt['revision'],
        'retry_identical': first_receipt == retry_receipt,
        'applied_rows': applied_once,
        'current_release': desk.panel_registry.current_panel(),
    }

    # 幕 5/6：厂标别名改指 + 迟到补货稿的逐行裁定。
    head = desk.panel_registry.current_panel()
    alias_initial = desk.panel_registry.publish({
        'base': head, 'operation_id': 'scope-alias-initial',
        'settings': {'mill_grade_aliases': {'XB-7': 'scope-mill-old'}},
        'upsert': [
            board_row(base_row, 'scope-mill-old', 'scope-mill-old-cue', 'Scope Mill Old Grade'),
            board_row(base_row, 'scope-mill-new', 'scope-mill-new-cue', 'Scope Mill New Grade'),
        ],
    })
    repoint_base = alias_initial['revision']
    repoint = desk.panel_registry.publish({
        'base': repoint_base, 'operation_id': 'scope-alias-repoint',
        'settings': {'mill_grade_aliases': {'XB-7': 'scope-mill-new'}},
    })
    replenish_body = {
        'base': repoint_base,  # 补货稿从别名仍指旧等级的旧版起笔
        'operation_id': 'scope-replenish-stale',
        'upsert': [
            board_row(base_row, 'scope-replenish-good-1', 'scope-replenish-good-cue-1', 'Scope Replenish Good One'),
            board_row(base_row, 'scope-replenish-good-2', 'scope-replenish-good-cue-2', 'Scope Replenish Good Two'),
            board_row(base_row, 'scope-replenish-stale', 'scope-replenish-stale-cue', 'Scope Replenish Stale Label',
                      mill_alias='XB-7', grade_ref='scope-mill-old'),
        ],
    }
    adjudicated = desk.panel_registry.publish(replenish_body)
    retry_adjudicated = desk.panel_registry.publish(dict(replenish_body))
    alias_query = resolve(desk, 'XB-7', 'scope-beat-6-label')
    old_alias_query = resolve(desk, 'XB-7', 'scope-beat-6-old-revision', revision=repoint_base)
    final_keys = {row['id'] for row in desk.panel_registry.panel_snapshot().plywood_grade_records}
    report['beat5_alias_repoint'] = {'repoint_revision': repoint['revision']}
    report['beat6_scope_adjudication'] = {
        'receipt': adjudicated,
        'retry_identical': adjudicated == retry_adjudicated,
        'good_batches_live': ['scope-replenish-good-1', 'scope-replenish-good-2'] in
                             [sorted(k for k in final_keys if k.startswith('scope-replenish-good'))],
        'stale_batch_published': 'scope-replenish-stale' in final_keys,
        'current_label_query': summarize_result(alias_query),
        'old_revision_label_query': summarize_result(old_alias_query),
    }
    report['ledger_tail'] = desk.panel_registry.ledger()[-6:]
    return report


def main(argv=None):
    with tempfile.TemporaryDirectory(prefix='timber-scope-') as folder:
        report = run_scope_demo(Path(folder))
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
