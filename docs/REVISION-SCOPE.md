# 发布稿生效范围裁定

板材词典的改稿不是“整稿全成或整稿全退”。发布簿（`grade_revisions`）在同一个
SQLite 事务内完成并发合并、逐行裁定与回执冻结；检索接口在出核验条目时再用
当前生效版对历史目录做下架掩码。回归见 `tests/test_revision_scope.py`，
可运行演练：

```sh
PYTHONPATH=src python3 -m timber_grades scope-demo
```

## 六类情形与裁定规则

| 叙述情形 | 系统行为 | 关键位置 |
| --- | --- | --- |
| 发布后核对哪些修订生效 | `/api/grades/resolve` 回报 `release`（请求版本）、`live_release`（当前头版）、每条目 `row_version` 与 `last_rule_release`；`GET /api/releases` 列出全部发布及其冻结回执 | `verified_grades/receipt.py`、`grade_revisions/service.py::ledger`、`server.py` |
| 两份并发改稿从同一旧版起笔且互不影响 | 迟到稿在写事务内对照 `base` 版与当前头版做域重叠判定：记录行主键集合、顶层设置键集合均不重叠时自动变基，生成下一个发布版，两份稿都生效；线程级并发由 `BEGIN IMMEDIATE` 串行化 | `grade_revisions/service.py::publish`、`grade_revisions/adjudication.py::overlapping_change_keys` |
| 改稿相互影响（同一行或同一设置键被两边修改） | 仍返回 `409 stale-base`，回执给出重叠域，调用方需对照新版重新起稿 | 同上 |
| 已下架批次查旧目录也开不出新核验单 | `remove` 墓碑、`ban` 永久撤回或当前版 `grade_status ∈ {closed,paused,withdrawn}` 的行，即使请求带 `revision=<旧版>` 也会在候选阶段被掩码，原因计入 `reasons.delisted-lot`；旧目录快照本身仍可读取用于审计 | `adjudication.py::current_delisted_keys`、`portal.py` |
| 发布回执丢失，同一稿重试 | 以 `operation_id` 为主键的 `applied` 表冻结首次回执；相同 `operation_id` + 相同稿件指纹重试直接回放同一回执，`applied` 与行版本都只写一次；同一 `operation_id` 携带不同内容返回 `409 operation-id-in-use` | `grade_revisions/service.py::replay_command` |
| 别名改指后，补货稿仍用别名登记旧等级 | 发布时逐行裁定：行上的厂标别名（`mill_alias` 等字段）命中现行 `mill_grade_aliases` 登记簿，但行声明等级（`grade_ref` 等，缺省为行 `id`）与登记簿当前指向不一致时，该行扣下，码 `mill-alias-target-drift`；别名未登记扣 `mill-alias-unregistered` | `adjudication.py::adjudicate_upserts` |
| 整稿生效范围由系统裁定 | 一稿只生成一个新版本：安全行正常写入，冲突行不进索引但写入 `publication_decisions` 留痕；回执含 `revision`、`upserted`、`held`、`accepted_rows`、`held_rows`、`scope.published_keys`、`scope.held`、`partial`、`rebased`、`base`。同稿其他批次不受牵连；重试回放同一张裁定回执 | `grade_revisions/service.py::publish` |

## 厂标别名登记簿

可选设置 `mill_grade_aliases`（也接受 `mill_aliases` / `grade_aliases` /
`factory_aliases` / `mill_label_aliases` 键，以及稿件顶层同名字段）是
“厂标别名 → 等级行 `id`”的确定性绑定，例如：

```json
{ "settings": { "mill_grade_aliases": { "XB-7": "birch-panel-bb" } } }
```

- 键按与检索相同的 NFKC + casefold 词元规范化；值必须是稳定等级标识。
- 登记簿校验失败（畸形映射、同一规范化别名指向两个等级、目标不是标识）
  属于设置级错误，整稿原子回滚（与 `yard_order_profile_aliases` 一致）。
- 检索原文恰好是已登记别名时，接口以该绑定为权威候选，走完整的资格、
  含水与选材核验；响应新增 `mill_alias_resolution`
  （`alias`、`grade_id`、`status`、`binding_release`、`row_version`）。
- 不发布该设置时，别名裁定与检索扩展完全不启用，旧行为不变。

## 历史版本与新核验单的边界

- `revision` 指定的是“按哪个发布版的谱系重建目录与倒排”，用于核对历史；
- 新核验单的签发还受**当前生效版**的下架/撤回状态约束：历史可查，
  死批次不可新开单；
- 已经签发并按 `request_id` 持久化的核验回执不可变，重放返回原结果；
  下架只影响之后的新 `request_id` 决策。
