# 数据校验规则引擎

接收各数据源提交的校验任务，按规则集分配可过期的校验租约，核对校验报告与异常记录。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 规则集换用办理

按规则集调度清单批量把编排中的旧规则换成已确认的新规则：

```sh
# 一次提交多条记录，逐条核对并返回逐套替换结果
curl -X POST http://127.0.0.1:8000/api/replacements/batches -H 'Content-Type: application/json' -d '{
  "batch_ref": "REPL-BATCH-1", "operator": "night-shift",
  "items": [
    {"ruleset": "S7", "old_rule": "R1", "new_rule": "R5"},
    {"ruleset": "S8", "old_rule": "R1", "new_rule": "R5"}
  ]}'
# 按同一批号复查（校验收尾后立刻再查即可看到生效）
curl http://127.0.0.1:8000/api/replacements/batches/REPL-BATCH-1
# 重提原批次：未生效的重新核对，已生效的保持原回执编号
curl -X POST http://127.0.0.1:8000/api/replacements/batches/REPL-BATCH-1/retry -H 'Content-Type: application/json' -d '{}'
# 规则执行端取当前已生效的整份编排
curl http://127.0.0.1:8000/api/replacements/rulesets/8/effective
```

逐套结果里 `effective` 表示立即生效并已发放回执；`state=waiting_validation`
表示要等该规则集在途校验办完，`state=waiting_rules` 表示新规则还没确认。
未生效的套不阻挡同批其它套生效，也不会改写规则集编排；只有整套新编排
可执行且没有在途校验时才会一次性换用整份编排并发放回执。同一规则集的换用
在单个写事务里完成，报表不会出现一半旧规则、一半新规则。

