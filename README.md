# 物流承运商招标调度服务

货主发布运输需求，承运商参与竞标报价，系统根据报价时效和运力评分自动匹配中标方并生成调度指令，衔接电子运单和签收对账。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 班表导入与到站上报

货站可成批导入包含停靠站与到发窗口的线路班表（`timetable` 模块），发布后成为班表生效单，在途跟踪据它接受到站上报。

- `POST /api/timetable/import`：成批导入班表。`format=csv` 时 `content` 传带表头的 CSV 文本（列：班表编号、起点城市、终点城市、站序、站名、到达窗口、发车窗口），窗口格式为 `YYYY-MM-DD HH:MM/YYYY-MM-DD HH:MM`；`format=json` 时传 `rows`。导入只生成草稿，错误（坏时段、重复路线等）定位到文件物理行，整批校验失败不写入任何记录。
- 同一班表编号内容一致时重投返回原版本；内容变化生成递增版本，执行「发布班表」后停用同起讫城市的旧生效单。未发布的草稿不参与到站校验，同一段运输同一时刻只有一份有效停靠次序。
- `POST /api/timetable/stations/report`：司机到站上报，同时校验班表生效单停靠次序、到发窗口与运单已确认的站点顺序，通过后把到站时刻交给运单（更新预计到达、追加站点快照）。运单首个中转站确认时锁定车辆实际采用的班表，之后改版不影响补报复核；历史到站记录保留当时班表编号与站名快照，重新导入不会改写。
- `GET /api/timetable/effective?origin=&destination=` 查询当前生效单；`GET /api/timetable/waybills/{运单id}/adopted` 查询车辆实际采用的班表。
