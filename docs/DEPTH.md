# 业务模块与运行边界

## 功能模块

| 模块 | 业务模块 | 功能 | 核心代码 | 单元测试 |
|---|---|---|---|---|
| M1 | plate_alias | 解析请求、约束与可检索词 | `src/valvebench/plate_alias/interpretation.py` | `tests/test_plate_alias.py` |
| M2 | water_catalog | 按发布时钟选择当前版本 | `src/valvebench/water_catalog/selection.py` | `tests/test_water_catalog.py` |
| M3 | valve_terms | 编制候选与来源证据 | `src/valvebench/valve_terms/ranking_signals.py` | `tests/test_valve_terms.py` |
| M4 | coupling_gate | 过滤不符合执行约束的记录 | `src/valvebench/coupling_gate/restrictions.py` | `tests/test_coupling_gate.py` |
| M5 | pressure_order | 择优与明确降级 | `src/valvebench/pressure_order/ordering.py` | `tests/test_pressure_order.py` |
| M6 | depot_issue | 产出操作回执并汇总 | `src/valvebench/depot_issue/outcome.py` | `tests/test_depot_issue.py` |
| M7 | requisition | 多件抢修领料单、跨柜配单与方案仲裁 | `src/valvebench/requisition/planner.py` | `tests/test_requisition_local.py` |

## 退化边界

| 边界 | 输入 | 风险 | 处理 | 代码位置 | 测试 |
|---|---|---|---|---|---|
| TRAP-45 | 组合字符、全角符号与 Emoji 混排 | 重写前后无法定位原文 | 保留原文 Unicode 区间 | `src/valvebench/plate_alias/service.py` | `tests/test_plate_alias.py::TestRequest::test_unicode_offsets` |
| TRAP-42 | 未来记录已到达但还未生效 | 提前参与结果 | 在读视图和候选来源按事件时间裁剪 | `src/valvebench/water_catalog/selection.py` | `tests/test_water_catalog.py::TestEdition::test_future_record_is_absent_at_query_time` |
| TRAP-26 | 旧游标与新游标竞争发布 | 覆盖当班变更 | 事务内对比游标并拒绝旧写入 | `src/valvebench/water_catalog/service.py` | `tests/test_water_catalog.py::TestEdition::test_stale_publication_is_rejected` |
| TRAP-54 | 规则或档案切换后复用旧检索结果 | 用旧来源生成新回执 | 当前来源摘要与可见列表共同标识，发布和回滚重算 | `src/valvebench/water_catalog/selection.py` | `tests/test_water_catalog.py::TestEdition::test_version_replay_restores_old_index` |
| TRAP-43 | 召回源空集 | 除零或误发一个兜底条目 | 明确零覆盖与空召回 | `src/valvebench/valve_terms/service.py` | `tests/test_valve_terms.py::TestCandidate::test_empty_corpus_remains_defined` |
| TRAP-23 | 临时限制结束时刻 | 相邻窗口被重复禁用 | 使用半开窗口 | `src/valvebench/coupling_gate/contracts.py` | `tests/test_coupling_gate.py::TestGate::test_half_open_control_window` |
| TRAP-19 | 全局和单记录限制同时命中 | 规则顺序改变处理结果 | 统一按阶段过滤并对结果归因 | `src/valvebench/coupling_gate/service.py` | `tests/test_coupling_gate.py::TestGate::test_overlapping_rules_are_order_independent` |
| TRAP-53 | 长短和空查询混合批请求 | 候选统计相互影响 | 独立计算候选和排序证据 | `src/valvebench/depot_issue/service.py` | `tests/test_depot_issue.py::TestWorkflow::test_online_and_separate_batch_agree` |
| TRAP-61 | 召回预算或排序 `limit` 一到就截断 | 截断之外的合格货本可凑齐整单却被漏算 | 领料规划不调用截断召回/排序，逐行对全部安全放行档案做规格匹配 | `src/valvebench/requisition/planner.py` | `tests/test_requisition_local.py::TestTruncationBypass::test_all_admitted_cards_are_scanned_beyond_recall_capacity` |
| TRAP-62 | 单柜可配齐但两柜能用巡检记录更扎实的阀件 | 少开柜早出发与证据更扎实之间的取舍没有统一判定 | 枚举最佳单柜/两柜方案，按证据与出发速度效用仲裁，保留双方案对比与原因码 | `src/valvebench/requisition/planner.py` | `tests/test_requisition_local.py::TestPlanArbitration` |
| TRAP-63 | 把合格备选件也计入各柜取货量 | 柜组对账虚增、领料与实际分到件不符 | 柜账只由选中方案的实际分配行汇总，备选仅计数不进 `cabinet_totals` | `src/valvebench/requisition/service.py` | `tests/test_requisition_local.py::RequisitionCase::assertPickup` |
| TRAP-64 | 接口/耐压/密封不符的阀件混入可配数量 | 发出不可用阀件 | 三项硬匹配 + 现货/柜位校验，不符计入原因码且不参与分配 | `src/valvebench/requisition/planner.py` | `tests/test_requisition_local.py::TestPooledCompletionAndManual::test_spec_pressure_seal_mismatches_never_count` |

运营员可使用 inspect 查看切换前后的诊断。人工处理、禁售和权限缺失由服务使用同一套查询链路产生。
