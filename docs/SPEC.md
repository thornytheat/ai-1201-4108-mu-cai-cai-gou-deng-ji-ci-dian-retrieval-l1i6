# 木材采购等级词典检索接口与数据

按结构字段匹配型号，筛选超湿或超预算批次，综合强度、含水与采购成本。

## 请求与回复

`POST /api/grades/resolve` 传入 `query`、整数 Unix 秒 `at`、可选 `request_id`、`limit`、`revision`、`previous` 和 `options`。`grade` 选择查询区，示例用 `interior`。`options.yard_order_profile` 可加边界条件。`ply_class_filter` 只能选择发布配置登记的来源。完整可运行请求在 `sample_data/request.json`。

输出结果包含判定时刻、发布版、当前生效版、状态、候选脱落原因与结果凭据。每个 `material_grade` 都指向明确的行版本。业务测量字段可随记录携带 `moisture_pct`、`sheet_gauge_mm`、`bend_grade_mpa`、`yard_wait_minutes`。额外计算值 `moisture_margin_pct` 的单位是 `percentage points`，并注明规则版本和参与计算的观察批次。

搜索尽量使用发布版与请求时刻确定的输入。相同请求标识携带不同内容或跨当前版本重放时返回 409。分页游标随目录版本失效。问答引用以 Unicode 字符位置切取原文。

## 发布与查询状态

持久化采用SQLite WAL 增量链和逐记录倒排变更。`base` 控制预期版本，`operation_id` 使写入可重试。`upsert` 写入完整行，`remove` 从目录中撤下，`ban` 是不可由回滚恢复的撤销。`settings` 是合并进版本配置的完整顶层字段集合。普通有效窗口统一使用左闭右开区间。`POST /api/rollbacks` 需要 `base`、`to` 与 `operation_id`，回滚生成新版本。

`GET /healthz` 返回就绪状态和版本。`GET /routes` 返回已启用接口。`GET /api/releases` 返回发布账（每个版本的 `revision`、`parent`、`operation_id` 与冻结回执）。读取请求须用 `application/json`，变更通过环境变量配置的操作员凭据授权。成功为 200，校验错误包含 `error` 与 `message`，过期游标和状态冲突为 409。

## 并发与生效范围裁定

发布以 `operation_id` 幂等：回执丢失后同一稿件重试只生效一次，同一 `operation_id` 携带不同内容返回 409。稿件 `base` 落后于当前版时，若其改动的记录主键与设置顶层键和当前版之间的变更域互不重叠，发布簿自动变基合并并生成新版本（回执 `rebased=true`、`base` 为起笔版本）；存在重叠域仍返回 409 `stale-base`。

`remove` 下架、`ban` 永久撤回或当前版 `grade_status` 为 closed/paused/withdrawn 的批次，即使查询显式指定旧 `revision`，也不会进入新核验条目，脱落原因计为 `delisted-lot`；旧目录快照仍可读取。

稿件可在 `settings.mill_grade_aliases` 发布“厂标别名 → 等级行 id”绑定。发布时逐行裁定：行引用的别名与登记目标和行声明等级不一致时，该行以 `mill-alias-target-drift` 扣下（别名未登记为 `mill-alias-unregistered`），其余行照常写入同一新版本；扣下行写入 `publication_decisions`，回执的 `accepted_rows`、`held_rows`、`scope`、`partial` 给出本稿的生效范围。检索命中登记别名时响应携带 `mill_alias_resolution`。详见 [REVISION-SCOPE.md](REVISION-SCOPE.md)。
