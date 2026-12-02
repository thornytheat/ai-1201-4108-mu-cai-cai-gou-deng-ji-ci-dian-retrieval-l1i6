from ..contracts import Rejected, decode, encode, identifier, integer, object_value
from .contracts import PlywoodGradeAmendment, panel_fingerprint
from .index_storage import ChainDB, update_plywood_grade_records, load_panel_release, load_panel_policy, latest_panel_release
from .adjudication import (
    adjudicate_upserts,
    overlapping_change_keys,
)


def replay_command(db, key, panel_payload):
    panel_stored = db.execute('SELECT content,event FROM applied WHERE operation=?', (key,)).fetchone()
    if panel_stored is not None:
        if panel_stored[0] != panel_payload:
            raise Rejected('operation-id-in-use', 'The publication token cannot be reused for another command', 409)
        return decode(panel_stored[1])
    return None


def branch_panel_release(db, current_panel, parent, command, panel_token, metadata, rules):
    panel_release = current_panel + 1
    db.execute('INSERT INTO releases VALUES (?,?,?)', (panel_release, parent, encode(rules)))
    report = {'revision': panel_release, 'parent': parent, **metadata}
    db.execute('INSERT INTO applied VALUES (?,?,?)', (panel_token, command, encode(report)))
    return report


def check_panel_base(db, panel_observed):
    current_panel = latest_panel_release(db)
    if panel_observed != current_panel:
        raise Rejected('stale-base', f'Compare against publication {current_panel} before updating', 409)
    return current_panel


class PlywoodGradeRegister:
    def __init__(self, path, panel_tokenizer, *, retire_plywood_grade_withdrawals=False, validate=None):
        self.chain = ChainDB(path)
        self.compile_terms = panel_tokenizer
        self.permanent = retire_plywood_grade_withdrawals
        self.validate = validate

    def current_panel(self):
        with self.chain.open_panel_transaction() as store:
            return latest_panel_release(store)

    def panel_snapshot(self, panel_edition_id=None):
        with self.chain.open_panel_transaction() as store:
            latest = latest_panel_release(store)
            panel_requested = latest if panel_edition_id is None else panel_edition_id
            return load_panel_release(store, panel_requested, latest)

    def ledger(self):
        """Return the publication ledger with the frozen receipt of each release."""
        with self.chain.open_panel_transaction() as store:
            receipts = {}
            for operation, event in store.execute('SELECT operation,event FROM applied'):
                try:
                    report = decode(event)
                except Rejected:
                    continue
                if isinstance(report, dict) and isinstance(report.get('revision'), int):
                    receipts[report['revision']] = {'operation_id': operation, 'receipt': report}
            return [
                {'revision': revision, 'parent': parent, **receipts.get(revision, {})}
                for revision, parent in store.execute('SELECT release,base FROM releases ORDER BY release')
            ]

    def _merge_extra_alias_registries(self, effective, entry):
        """Allow alias bindings carried alongside the amendment body to join the rules."""
        merged = dict(effective)
        registry = dict(merged.get('mill_grade_aliases') or {})
        for extra_key in ('mill_grade_aliases', 'mill_aliases', 'alias_bindings'):
            candidate = entry.extra.get(extra_key)
            if isinstance(candidate, dict):
                registry.update(candidate)
        if registry:
            merged['mill_grade_aliases'] = registry
        return merged

    def publish(self, panel_request_body):
        panel_entry = PlywoodGradeAmendment.from_body(panel_request_body)
        command = panel_fingerprint(['append-delta', panel_request_body])
        with self.chain.open_panel_transaction(append=True) as store:
            replayed = replay_command(store, panel_entry.operation_id, command)
            if replayed is not None:
                # 发布回执丢失后的重试：同一稿、同一 operation_id 只生效一次，
                # 直接回放首次裁定并冻结的回执。
                return replayed

            current_panel = latest_panel_release(store)
            base_panel = panel_entry.panel_version
            rebased = False
            if base_panel != current_panel:
                # 并发改稿：迟到稿从旧版起笔。若它与当前版之间没有重叠的
                # 记录或设置域，自动变基合并，两份改稿都能生效；存在重叠
                # 则仍要求调用方对照新版重新起稿。
                base_edition = load_panel_release(store, base_panel, current_panel)
                head_edition = load_panel_release(store, current_panel, current_panel)
                draft_record_keys = ({row['id'] for row in panel_entry.upserts}
                                     | set(panel_entry.withdrawals) | set(panel_entry.revocations))
                overlap = overlapping_change_keys(
                    draft_record_keys=draft_record_keys,
                    draft_setting_keys=set(panel_entry.panel_rules),
                    base_edition=base_edition,
                    head_edition=head_edition,
                    base_rules=base_edition.panel_rules,
                    head_rules=head_edition.panel_rules,
                )
                if overlap:
                    sample = ', '.join(sorted(overlap)[:5])
                    raise Rejected('stale-base',
                                   f'Compare against publication {current_panel} before updating; overlapping changes: {sample}',
                                   409)
                rebased = True

            for entity in panel_entry.upserts:
                if store.execute('SELECT blocked_at FROM blocked_objects WHERE object_key=?', (entity['id'],)).fetchone():
                    raise Rejected('record-revoked', 'The identifier was permanently withdrawn', 409)

            effective = load_panel_policy(store, current_panel) | panel_entry.panel_rules
            effective = self._merge_extra_alias_registries(effective, panel_entry)
            if self.validate is not None:
                self.validate(effective)

            # 系统逐行裁定生效范围：与现行厂标别名绑定冲突的行被扣下并
            # 留痕，同稿其他批次照常发布。
            accepted_upserts, held_decisions = adjudicate_upserts(panel_entry.upserts, effective)

            removed = panel_entry.withdrawals + panel_entry.revocations
            panel_blocked = removed if self.permanent else panel_entry.revocations
            metrics = {
                'upserted': len(accepted_upserts),
                'withdrawn': len(panel_entry.withdrawals),
                'retired': len(panel_blocked),
                'held': len(held_decisions),
            }
            scope = {
                'published_keys': [row['id'] for row in accepted_upserts],
                'withdrawn_keys': list(panel_entry.withdrawals),
                'revoked_keys': list(panel_entry.revocations),
                'held': list(held_decisions),
            }
            metadata = {
                **metrics,
                'partial': bool(held_decisions),
                'adjudicated': True,
                'scope': scope,
                'published_keys': [row['id'] for row in accepted_upserts],
                'accepted_rows': [row['id'] for row in accepted_upserts],
                'held_rows': list(held_decisions),
                'decisions': list(held_decisions),
                'rebased': rebased,
                'base': base_panel,
            }
            panel_record = branch_panel_release(store, current_panel, current_panel, command,
                                                panel_entry.operation_id, metadata, effective)
            update_plywood_grade_records(store, panel_record['revision'], accepted_upserts,
                                         removed, panel_blocked, self.compile_terms)
            for decision in held_decisions:
                store.execute(
                    'INSERT INTO publication_decisions (operation,object_key,decision,code,detail,recorded_at) '
                    "VALUES (?,?,?,?,?,CAST(strftime('%s','now') AS INTEGER))",
                    (panel_entry.operation_id, decision['id'], decision.get('decision', 'held'),
                     decision['code'], encode(decision)),
                )
            return panel_record

    def rollback(self, panel_request_body):
        transfer = object_value(panel_request_body, 'rollback')
        if transfer.keys() != {'base', 'operation_id', 'to'}:
            raise Rejected('invalid-rollback', 'Select a target revision and supply the source revision')
        panel_token = identifier(transfer['operation_id'], 'operation_id')
        panel_requested = integer(transfer['to'], 'to', 1)
        base = integer(transfer['base'], 'base')
        command = panel_fingerprint(['switch-ancestor', panel_request_body])
        with self.chain.open_panel_transaction(append=True) as store:
            already = replay_command(store, panel_token, command)
            if already is not None:
                return already
            panel_head = check_panel_base(store, base)
            if panel_requested >= panel_head:
                raise Rejected('invalid-rollback', 'A revision can only be restored from an earlier publication')
            return branch_panel_release(store, panel_head, panel_requested, command, panel_token,
                                        {'rollback_from': panel_head}, load_panel_policy(store, panel_requested))

    def decide(self, yard_order_profile, panel_request_body, evaluate_panel):
        panel_payload = panel_fingerprint(panel_request_body)
        reader = yard_order_profile.actor.owner_key
        with self.chain.open_panel_transaction(append=True) as store:
            panel_head = latest_panel_release(store)
            if not panel_head:
                raise Rejected('catalog-empty', 'No changes have been published yet', 503)
            panel_version = panel_head if yard_order_profile.panel_edition_id is None else yard_order_profile.panel_edition_id
            former = store.execute('SELECT principal,content,evaluated_head,statement FROM issued WHERE request=?',
                                   (yard_order_profile.panel_token,)).fetchone()
            if former is not None:
                if former[:3] != (reader, panel_payload, panel_head):
                    raise Rejected('decision-id-in-use', 'The prior decision has different inputs or a different head', 409)
                return decode(former[3])
            parent = None
            if yard_order_profile.previous is not None:
                previous = store.execute('SELECT statement FROM issued WHERE request=? AND principal=?',
                                         (yard_order_profile.previous, reader)).fetchone()
                parent = decode(previous[0]) if previous else None
            panel_edition = load_panel_release(store, panel_version, panel_head)
            # 当前生效版始终随裁定传入：即使请求指定旧目录，已下架批次也
            # 不能据此开出新核验单。
            head_edition = panel_edition if panel_version == panel_head else load_panel_release(store, panel_head, panel_head)
            statement = evaluate_panel(panel_edition, None, parent, head_edition)
            store.execute('INSERT INTO issued VALUES (?,?,?,?,?)',
                           (yard_order_profile.panel_token, reader, panel_payload, panel_head, encode(statement)))
        return statement
