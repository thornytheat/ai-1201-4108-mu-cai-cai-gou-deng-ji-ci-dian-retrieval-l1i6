"""发布稿生效范围裁定（TRAP-61..64）。

质检员核对词典修订时，发布簿需要回答两个问题：

1. 两份从同一旧版起笔、彼此不重叠的改稿，都应能并入当前发布版；
2. 一份稿里只有部分批次与现行厂标别名绑定冲突时，系统只扣下冲突行，
   其余批次照常生效——既不整稿退回耽误同稿批次，也不让冲突行带着旧
   等级进入索引，导致采购按料签查错等级。

本模块只做纯裁定：输入当前生效规则与待写入行，输出 ``accepted`` 与
``holds``；真正的落库与回执由 :mod:`timber_grades.grade_revisions.service`
在同一个发布事务内完成。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..contracts import Rejected, encode
from ..species_spellings.formulation import panel_tokens

#: 当下已下架（从当前生效目录撤下或被永久撤回）的批次，即使请求指定旧
#: 目录版本，也不得再开出新的核验条目。
DELISTED_REASON = 'delisted-lot'

#: 补货稿仍用已被改指的厂标别名登记旧等级。
ALIAS_DRIFT_CODE = 'mill-alias-target-drift'
#: 稿子里声明了厂标别名，但现行别名登记簿里没有这个别名。
ALIAS_UNREGISTERED_CODE = 'mill-alias-unregistered'

#: 可能承载“厂标别名 → 等级标识”登记簿的设置键（按优先级识别）。
MILL_ALIAS_SETTINGS_KEYS = (
    'mill_grade_aliases',
    'mill_aliases',
    'grade_aliases',
    'factory_aliases',
    'mill_label_aliases',
)

#: 行上可能书写厂标/料签别名的字段。
ROW_ALIAS_FIELDS = (
    'mill_alias',
    'mill_grade_alias',
    'factory_alias',
    'label_alias',
    'mill_label',
    'mill_stamp',
)

#: 行上声明“本批登记的是哪个等级”的字段；缺省时以行主键 ``id`` 为准。
ROW_GRADE_REF_FIELDS = (
    'grade_ref',
    'registered_grade',
    'grade_key',
    'grade_id',
    'target_grade',
    'target_grade_id',
    'mill_grade',
    'material_grade',
    'grade',
)

_GRADE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}')


def alias_key(text: str) -> tuple[str, ...]:
    """把厂标别名规范化为与检索词典一致的折叠词元组。"""
    return panel_tokens(text)


def mill_alias_registry(rules: dict) -> dict[tuple[str, ...], str]:
    """读取并校验现行“厂标别名 → 等级行主键”登记簿。

    登记簿是可选设置：目录没有登记任何厂标别名时返回空映射，裁定与检索
    行为与旧版完全一致。
    """
    entries = None
    source_key = None
    for key in MILL_ALIAS_SETTINGS_KEYS:
        if key in rules:
            if entries is not None:
                raise Rejected('invalid-mill-aliases',
                               'only one mill alias registry may be published')
            entries = rules[key]
            source_key = key
    if entries is None:
        return {}
    if not isinstance(entries, dict) or len(entries) > 1000:
        raise Rejected('invalid-mill-aliases', f'{source_key} must be a bounded object')
    clean: dict[tuple[str, ...], str] = {}
    for source, target in entries.items():
        if not isinstance(source, str) or not source.strip() or len(source) > 120:
            raise Rejected('invalid-mill-aliases', 'mill alias keys must be short nonblank text')
        if not isinstance(target, str) or not target.strip() or len(target) > 120:
            raise Rejected('invalid-mill-alias-target', 'each mill alias must name one grade record')
        key = alias_key(source)
        if not key:
            raise Rejected('invalid-mill-aliases', 'mill alias keys must contain searchable words')
        target_normalized = target.strip()
        if not _GRADE_ID.fullmatch(target_normalized):
            raise Rejected('invalid-mill-alias-target',
                           'mill alias target must be a stable grade identifier')
        if key in clean and clean[key] != target_normalized:
            raise Rejected('ambiguous-mill-alias', 'a normalized mill alias cannot point at two grades')
        clean[key] = target_normalized
    return clean


def row_alias_references(row: dict) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """返回行上声明的全部厂标别名引用 ``(字段名, 原文, 规范化键)``。"""
    references = []
    for field in ROW_ALIAS_FIELDS:
        value = row.get(field)
        if isinstance(value, str) and value.strip():
            references.append((field, value.strip(), alias_key(value)))
    return tuple(references)


def row_asserted_grade(row: dict) -> str:
    for field in ROW_GRADE_REF_FIELDS:
        value = row.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return str(row['id'])


@dataclass(frozen=True)
class RowVerdict:
    accepted: bool
    decision: dict | None = None


def adjudicate_row(row: dict, rules: dict) -> RowVerdict:
    """裁定单条待写入行是否可以进入本次发布（按规则即时读取登记簿）。"""
    return adjudicate_row_with_registry(row, mill_alias_registry(rules))


def adjudicate_row_with_registry(row: dict, registry: dict[tuple[str, ...], str]) -> RowVerdict:
    """与 :func:`adjudicate_row` 相同，但复用已校验的登记簿。

    规则只在目录发布了厂标别名登记簿时生效：

    * 行上的别名已登记，但行声明的等级与登记簿当前指向不一致 →
      ``mill-alias-target-drift``，扣下该行；
    * 行上显式声明了专用别名字段，但别名不在登记簿中 →
      ``mill-alias-unregistered``，扣下该行；
    * 其余行一律放行（包括完全不携带厂标别名的同稿批次）。
    """
    references = row_alias_references(row)
    if not registry or not references:
        return RowVerdict(True)

    resolved = None
    for field, text, key in references:
        if key in registry:
            resolved = (field, text, key, registry[key])
            break

    if resolved is None:
        field, text, _key = references[0]
        return RowVerdict(False, {
            'id': row['id'],
            'code': ALIAS_UNREGISTERED_CODE,
            'message': f'mill alias {text!r} from {field} is not registered in the current catalog',
            'alias': text,
            'alias_field': field,
            'decision': 'held',
        })

    field, text, key, target = resolved
    asserted = row_asserted_grade(row)
    if target != asserted:
        return RowVerdict(False, {
            'id': row['id'],
            'code': ALIAS_DRIFT_CODE,
            'message': (f'mill alias {text!r} now points to grade {target!r}, '
                        f'but this replenishment row registers {asserted!r}'),
            'alias': text,
            'alias_field': field,
            'alias_key': ' '.join(key),
            'alias_target': target,
            'registered_grade': asserted,
            'decision': 'held',
        })
    return RowVerdict(True)


def adjudicate_upserts(upserts, rules):
    """把一稿的全部 upsert 拆成 ``(accepted_rows, held_decisions)``。

    保持原稿顺序；裁定是逐行独立的，一条冲突不会连累同稿其他批次。
    """
    registry = mill_alias_registry(rules)
    accepted = []
    held = []
    for row in upserts:
        verdict = adjudicate_row_with_registry(row, registry)
        if verdict.accepted:
            accepted.append(row)
        else:
            held.append(verdict.decision)
    return tuple(accepted), tuple(held)


def snapshot_record_map(edition) -> dict[str, str]:
    """版本快照中 ``行主键 -> 规范化行内容``，用于并发改稿的重叠判定。"""
    return {record['id']: encode(record) for record in edition.plywood_grade_records}


def changed_settings_keys(base_rules: dict, head_rules: dict) -> frozenset[str]:
    """两个发布版之间顶层设置键的差异（值按规范化 JSON 比较）。"""
    keys = base_rules.keys() | head_rules.keys()
    changed = set()
    for key in keys:
        if encode(base_rules.get(key)) != encode(head_rules.get(key)):
            changed.add(key)
    return frozenset(changed)


def overlapping_change_keys(*, draft_record_keys, draft_setting_keys,
                            base_edition, head_edition, base_rules, head_rules) -> frozenset[str]:
    """返回与迟到稿相冲突的变更域标识。

    记录域以“旧版快照 → 当前版快照”中发生增删改的行主键为准；设置域以
    两个版本间值发生变化的顶层键为准。两边都不重叠时，两份从同一旧版
    起笔的改稿互不影响，可以自动变基合并。
    """
    base_records = snapshot_record_map(base_edition)
    head_records = snapshot_record_map(head_edition)
    intervening_records = {
        key for key in base_records.keys() | head_records.keys()
        if base_records.get(key) != head_records.get(key)
    }
    record_overlap = set(draft_record_keys) & intervening_records
    setting_overlap = set(draft_setting_keys) & changed_settings_keys(base_rules, head_rules)
    return frozenset(record_overlap | {f'settings:{key}' for key in setting_overlap})


#: 行级状态中表示批次已下架/暂停/撤回的取值（当前版状态优先于旧目录）。
DELISTED_STATUSES = frozenset({'closed', 'paused', 'withdrawn'})


def current_delisted_keys(requested_edition, head_edition) -> frozenset[str]:
    """请求的历史目录中，在当前生效版里已经下架/撤下的行主键。

    两类“已下架”都覆盖：

    * 当前版快照沿现行谱系排除了 ``remove`` 墓碑与 ``blocked_objects``
      永久撤回（旧版有、当前版没有）；
    * 当前版同一行的 ``grade_status`` 已变为 closed/paused/withdrawn。

    查旧目录仍可读到这些行的历史数据，但新核验单不得再针对它们签发。
    当前版查询（请求版本就是 head）不走这道额外掩码，行状态仍由资格
    筛选逐条给出原因码。
    """
    if head_edition is None or requested_edition.panel_edition_id == head_edition.panel_edition_id:
        return frozenset()
    head_records = {record['id']: record for record in head_edition.plywood_grade_records}
    delisted = set()
    for record in requested_edition.plywood_grade_records:
        key = record['id']
        current = head_records.get(key)
        if current is None or current.get('grade_status') in DELISTED_STATUSES:
            delisted.add(key)
    return frozenset(delisted)


def resolve_mill_alias_query(panel_query, edition) -> dict | None:
    """若检索原文正好是现行厂标别名，返回别名 → 等级的消解结果。"""
    registry = mill_alias_registry(edition.panel_rules)
    if not registry:
        return None
    raw_text = panel_query.yard_order_profile.text
    candidate_keys = [alias_key(raw_text)]
    terms = tuple(panel_query.panel_terms)
    if terms not in candidate_keys:
        candidate_keys.append(terms)
    for key in candidate_keys:
        if not key or key not in registry:
            continue
        target = registry[key]
        record = next((row for row in edition.plywood_grade_records if row['id'] == target), None)
        resolution = {
            'alias': ' '.join(key),
            'grade_id': target,
            'binding_release': edition.panel_edition_id,
        }
        if record is None:
            resolution['status'] = 'target-unavailable'
        else:
            resolution['status'] = 'resolved'
            resolution['grade_caption'] = record.get('grade_caption')
            resolution['row_version'] = record.get('_revision')
        return resolution
    return None
