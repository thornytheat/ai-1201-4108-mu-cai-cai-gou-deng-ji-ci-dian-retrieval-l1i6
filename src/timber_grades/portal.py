from collections import Counter
from dataclasses import replace
from pathlib import Path

from .contracts import PlywoodGradeMatch, YardOrderProfile, decode
from .grade_revisions.service import PlywoodGradeRegister
from .grade_revisions.adjudication import (
    DELISTED_REASON,
    current_delisted_keys,
    mill_alias_registry,
    resolve_mill_alias_query,
)
from .species_spellings.service import parse_panel_query, review_verify_dictionary
from .mill_grade_index.contracts import PlywoodGradeRecall
from .mill_grade_index.service import index_plywood_grade, retrieve_plywood_grades
from .strength_standards.service import screen_plywood_grades, visible_plywood_grades
from .moisture_readings.service import context_for_plywood_grades
from .lot_tradeoffs.service import order_panel_matches
from .verified_grades.service import write_verified_grades

TITLE = '木材采购等级词典检索'
PACKAGE = 'timber_grades'
PANEL_LOOKUP = '/api/grades/resolve'
PANEL_EXPOSURE_ENABLED = False


class PlywoodGradeDesk:
    def __init__(self, path):
        self.panel_registry = PlywoodGradeRegister(path, index_plywood_grade, retire_plywood_grade_withdrawals=False, validate=check_panel_publication)

    def health(self):
        panel_edition_id = self.panel_registry.current_panel()
        return {'service': PACKAGE, 'status': 'ready' if panel_edition_id else 'waiting-for-catalog', 'release': panel_edition_id}

    def seed(self, path):
        bundle = decode(Path(path).read_text(encoding='utf-8'))
        return self.panel_registry.publish(bundle['initial'])

    def search(self, panel_request_body, actor):
        yard_order_profile = YardOrderProfile.from_body(panel_request_body, actor)

        def evaluate_panel(panel_edition, traffic, prior_panel_receipt, head_edition=None):
            panel_query = parse_panel_query(yard_order_profile, panel_edition.panel_rules)

            panel_visible, panel_exclusions = visible_plywood_grades(panel_edition, panel_query)

            # 已下架批次对新核验单永久不可签发：即使请求显式指定旧目录
            # 版本，也要用当前生效版把这些行从候选中掩码并记录脱落原因。
            delisted = current_delisted_keys(panel_edition, head_edition)
            if delisted:
                visible_keys = {record['id'] for record in panel_visible}
                masked = delisted & visible_keys
                if masked:
                    panel_visible = tuple(record for record in panel_visible if record['id'] not in masked)
                    panel_exclusions = Counter(panel_exclusions) | Counter({DELISTED_REASON: len(masked)})

            # 厂标别名精确命中是发布簿裁定的身份绑定：直接把登记簿当前
            # 指向的等级行作为权威候选，再走同一套资格/含水/权衡核验。
            mill_resolution = resolve_mill_alias_query(panel_query, panel_edition)
            if mill_resolution is not None:
                panel_query = replace(panel_query, mill_alias_resolution=mill_resolution)
                target_key = mill_resolution.get('grade_id')
                target_record = next((record for record in panel_visible if record['id'] == target_key), None)
                if target_record is not None and mill_resolution.get('status') == 'resolved':
                    pool = PlywoodGradeRecall(
                        (PlywoodGradeMatch(target_record, 100.0, ('mill-alias-binding',)),),
                        len(panel_visible), 0)
                else:
                    pool = PlywoodGradeRecall((), len(panel_visible), 0)
            else:
                pool = retrieve_plywood_grades(panel_query, panel_edition, panel_visible)

            panel_eligible_pool = screen_plywood_grades(pool.panel_matches, panel_query, panel_edition.panel_rules)
            if panel_exclusions:
                rejection_counts = Counter(panel_eligible_pool.panel_rejections)
                rejection_counts.update(panel_exclusions)
                panel_eligible_pool = replace(panel_eligible_pool, panel_rejections=dict(rejection_counts))
            contextual = context_for_plywood_grades(panel_eligible_pool.panel_eligible, panel_query, panel_edition, traffic)
            selected = order_panel_matches(contextual, panel_query, panel_edition.panel_rules)
            return write_verified_grades(panel_edition, panel_query, pool, panel_eligible_pool, contextual, selected)

        return self.panel_registry.decide(yard_order_profile, panel_request_body, evaluate_panel)


def check_panel_publication(panel_rules):
    review_verify_dictionary(panel_rules)
    mill_alias_registry(panel_rules)
