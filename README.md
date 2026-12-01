> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 供水支管阀件替换检索

供水维修库管员处理供水抢修件的铭牌与接口要求。服务产出可复核接口规格和耐压依据的备件领料建议。
[请求与发布契约](docs/SPEC.md) · [规则和退化场景](docs/DEPTH.md)

## 本地演示

```sh
PYTHONPATH=src python3 -m valvebench.cli demo
python3 -m unittest
```

演示在临时数据库中执行正常决策、业务变更、退化决策与回滚。`diagnostics` 包含来源版本、过滤原因和排序证据。

## HTTP 服务

```sh
docker compose up -d --build --wait
curl http://127.0.0.1:18210/healthz
curl http://127.0.0.1:18210/routes
```

Compose 使用固定时钟的演示档案，端口只绑定本机。演示请求和变更数据位于 `sample_data/valve_cards.json`。
决策端点是 `POST /replacement`。在本地演示中可用 `Authorization: Bearer field-demo-local`。
接入真实数据时直接启动 `python3 -m valvebench.api --db state/decisions.sqlite`，通过环境变量配置运营端与读取端身份，按《请求与发布契约》导入档案。

## 连续操作

`cli seed` 写入初始示例，`cli publish FILE` 发布增量，`cli versions` 查看切换历史。
`cli replacement FILE` 执行在线决策，`cli inspect FILE` 查看分模块证据，`cli rollback FILE` 恢复历史快照。
`FILE` 支持 `-` 作为标准输入。CLI 命令通过 `PYTHONPATH=src python3 -m valvebench.cli` 调用。

## 多件抢修领料单

从同一检索入口提交多行领料单（`POST /requisition`，或在 `POST /replacement` 请求体中带 `lines`），
回执给出各柜实际取货量。规划扫描全部安全放行档案，不受召回预算与 `limit` 截断影响；
接口规格、耐压、密封不符的阀件不计入可配数量。单柜能配齐时，系统在“少开柜早出发”与
“两柜使用巡检记录更扎实的阀件”之间按效用仲裁；单柜不足时合格库存凑得齐就出整单，凑不齐转人工。
各柜对账只认本单选中方案实际分到的件数。完整契约见 [docs/SPEC.md](docs/SPEC.md)。

```sh
PYTHONPATH=src python3 -m valvebench.cli --db /tmp/req-demo.sqlite seed \
  --sample sample_data/requisition_cards.json
PYTHONPATH=src python3 -m valvebench.cli --db /tmp/req-demo.sqlite requisition \
  sample_data/requisition_order.json
```

HTTP 演示（固定时钟档案，本机端口）：

```sh
PYTHONPATH=src python3 -m valvebench.api --db /tmp/req-demo-http.sqlite \
  --sample sample_data/requisition_cards.json --port 18211
curl -s -H 'Authorization: Bearer field-demo-local' \
  -H 'Content-Type: application/json' \
  --data @sample_data/requisition_order.json http://127.0.0.1:18211/requisitions
```

