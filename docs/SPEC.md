# 业务接口与发布契约

`POST /replacement` 接收对象。`text` 为查询内容，`context` 包含业务参数，`limit` 限制返回条数。
`session` 与正整数 `turn` 必须一起出现。只有运营角色可以显式回放 `at`。时间为 UTC Unix 秒，区间左闭右开。
请求中的角色字段不参与授权。HTTP 角色由凭证分配，CLI 的 `--role` 由已获本地数据库访问权限的操作员传入。

`GET /healthz` 返回健康状态和当前发布游标。`GET /routes` 列出所有路由。
`POST /replacement/batch` 接收最多 30 个无会话请求，返回逐条结果与汇总。
`POST /replacement/inspect` 返回查询归一、来源、许可过滤、召回和排序的统计，需要运营角色。

## 多件抢修领料单

`POST /requisition`（别名 `POST /requisitions`、`POST /replacement/requisition`）接收多件领料单；
`POST /replacement` 的请求体只要带非空 `lines`/`items` 行数组（或 `context.lines`、`context` 为行数组）
也会自动进入同一套领料规划，因此无需离开现有阀件检索入口。

请求体为对象：`at` 为 UTC Unix 秒（默认当前时钟；非运营角色只能用当前时钟），`order_id` 可选，
`policy` 可选覆盖；`lines` 为 1–50 行，每行含唯一 `id`、可选 `text`，以及 `context`（或行内扁平字段）：
`fit` 接口规格、`pressure_bar` 耐压要求、`seal` 密封族、`quantity` 件数（1–1000）、`zone`、`range` 认证工作区间。
行也接受 `profile`/`interface`、`pressure`、`gasket`、`qty`/`units`/`count`/`demand`/`amount`/`pieces` 等别名。

规划不复用召回预算与排序 `limit` 截断后的候选：每行都走既有归一、版本裁剪、可见性与安全闸链路，
随后对**全部放行档案**按接口规格（`profiles` 含 `fit`、`range` 被覆盖）、耐压（认证 `pressure_bar` ≥ 要求）、
密封（`seals` 含要求族）和现货（`on_hand` > 0、有柜位）逐条判定可配数量；巡检记录强度（`checks`/`quality`
折算的 `inspection_support`）只参与方案择优，不构成 disqualify。

决策与回执：

* 存在单柜可配齐整单时，枚举最佳单柜方案与最佳两柜方案，按 `config.requisition`（或请求 `policy`）的
  `evidence_weight`/`departure_weight`/`stop_cost` 计算效用，默认权重 0.7/0.3、每多一柜折减 0.35；
  效用相同优先少开柜。被选中的方案给出 `status="issue-requisition"` 与 `reason`
  （`single-cabinet-earlier-departure` 或 `split-cabinet-stronger-inspection`），
  `requisition.comparison` 保留两套方案的分数与巡检增益。
* 无单柜配齐但全部合格库存可凑齐时，跨柜出整单，`reason="multi-cabinet-completes-order"`。
* 合格库存凑不齐时 `status="manual-review"`、`items=[]`、`reason="insufficient-qualified-stock"`，
  每行给出 `required_units`/`qualified_units`/`shortfall_units` 与排除原因。
* 回执顶层 `collection_by_cabinet` 与 `cabinet_pickup` 给出各柜实际取货量
  （`collect_parts`、`verified_codes`、`narrowest_bar`）；`reconciliation.cabinet_totals`
  只汇总本单中选中方案实际分到的件数，未入选的合格备选件计入 `alternative_candidate_occurrences` 但不进柜账。
  回执同样带 `cursor`、`generation`、`edition_digest`、`receipt` 与 `audit`，并写入 receipts 台账；
  相同请求与游标重放返回同一回执。

## 发布与回滚

`POST /publications` 需要 `expected_cursor`、`effective` 和 `patch`。
`records` 用于全量档案，`changes` 接收包含 `action`、`id`、`at` 的记录级事件。`upsert` 另带 `record`。
档案记录需要 `id`、`label`，可带 `begin`、`until`、`updated`、`text`、`tags`、`roles` 与 `meta`。
发布游标单调递增。SQLite 事务并发比较当前游标。冲突返回 409，运营员可查看 `GET /versions` 后重提。
回滚请求提供 `expected_cursor`、`generation`、`effective`。回滚产生新游标，保留中间发布历史。
回执包含游标、来源摘要、原因码、匹配证据和实际业务行动。需要转人工时 `status` 为 `manual-review`。

## 身份与部署

`OPERATOR_KEY` 提供运营密钥。`READER_KEYS` 为 JSON 对象，键是读取密钥，值形如 `{"id":"reader-01","roles":["membership"]}`。
`--sample` 会加载演示角色和固定时钟，供本机操作。服务接收最大 512 KB 的请求体。持久化文件启用 SQLite WAL。
具体的档案字段、查询、变更与业务状态可以查看本工程自带的数据文件。
