# 泊酿循环·空桶押金承接

小型饮料分拨点扫描空桶序号时常遇到代收协议各异和接口不兼容的情况。业务系统联合品牌所有权、已登记序号、经检验接口和剩余回收容量计算现场兑付地点。

交接结果为可现场退回的回收方名单、逐桶兑付金额与召回证据。

## 本地运行

使用 Python 3.11.2。应用只依赖标准库，SQLite 以 WAL 模式保存状态。
在新数据文件上运行演示。命令接受 JSON 文件，也可使用 `-` 从标准输入读取。

```sh
python3 -m app walkthrough
python3 -m unittest
```

逐步执行同一流程时，使用一个新的 SQLite 文件。

```sh
export CATALOG_DB=data/example.sqlite3
python3 -m app seed
python3 -m app demo
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m app --actor demo-viewer --role viewer search examples/after-query.json
python3 -m app deltas --limit 4
```

正常样例首条结果为 `KD-23`。异常样例结果为空或需澄清。
可在已配置 pytest 的测试环境中运行 `pytest -q`。

## 到柜询问分拨

一张单代表一次到柜询问，同一桶次日再来是另一张单；同一张单因信号差在多台柜机重发仍沿用原单号，
不会另开新单。因此当班拒收率的分母只数实际到柜询问单：两张单一张拒收就是 50%，扫码重试不影响分母。

```sh
python3 -m app --role editor dispatch inquiry inquiry.json --key scan-1   # 开单或同号重发
python3 -m app --role editor dispatch reject rejection.json --key rej-1   # 拒收/迟到补登（幂等）
python3 -m app --role editor dispatch suspend suspension.json --key sus-1 # KD-23 停收
python3 -m app --role editor dispatch reroute reroute.json --key rr-1     # 改去 KD-51，沿用原单号
python3 -m app --role viewer dispatch ticket T-100                        # 同号查询
python3 -m app --role viewer dispatch stats                               # 当班拒收率与停收后分段
```

停收生效后到达的询问被劝离，答复不再指向东码头并给出有空位的备选回收点；柜机确认与柜员核纸单确认的
改去向都不另算一次询问。8 台柜机同时补发由单写者线程串行提交，扫码耗时第 95 百分位数不超过 120 毫秒。


## 业务流程

- 09:00 拉取回收点能力表。
- 扫描 HA-100 的空桶并记录上次盛装。
- 合并登记序号与已核定接口召回。
- 根据当班停收单更新回收点状态。
- 再次检索并按单桶序号确认押金兑付。

## HTTP 服务

通过环境变量传入三枚不同、长度至少 24 位的 ASCII 令牌。
`viewer` 可查询和反馈，`editor` 可导入和预演，`publisher` 可发布、回滚和审计。
`CATALOG_DB` 指定本地 SQLite 文件。`CATALOG_PORT` 可覆盖 Compose 的宿主机端口。

```sh
export CATALOG_VIEWER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_EDITOR_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_PUBLISHER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
docker compose up --build -d
```

默认 Compose 端口为 19902，健康检查为 `/healthz`。本地可运行 `python3 -m app serve --seed`。
可用接口见 [HTTP 字段](docs/http.md)，同页列出上线与回滚规则。

## 目录结构

```text
app/                  Python 应用入口、命令和 HTTP 服务
  access.py           三角色授权与请求身份
  cli*.py             JSON 子命令、输入解析和错误退出
  http_api.py         ThreadingHTTPServer 与请求并发上限
  protocol.py         版本化 HTTP 路由及 JSON 请求边界
  db.py / schema.py   SQLite WAL 初始化、事务和表约束
  inventory.py        有序输入、软撤回与草稿快照
  postings.py         版本化倒排词项及增量更新
  releases.py         发布代次、校验与回滚
  release_checks.py   样例预演及校验签名
  search.py           请求读取固定代次并分发给领域引擎
  mutations.py        在同一事务内执行领域操作和重新发布
  feedback.py        曝光与反馈登记
  journal.py         幂等回执和审计事件
  dispatch.py        到柜询问分拨：同号去重、拒收率、停收、改去向（单写者串行）
  dispatch_domain.py 分拨域状态机、柜机台账与旧纸单可办事项
  domain/            本业务查询、写入规则与演示数据
    contracts.py    项目约定、演示数据和可用操作
    engine.py       在线检索、推荐或答案选择
    workflow.py     业务变更校验及生成记录变更
    matching.py      查询和写入共用的业务规则
tests/               unittest 业务规则、并发、发布与端到端测试
examples/            正常查询、异常查询和上线操作 JSON
docs/                HTTP 合约和发布运行说明
Dockerfile           固定到 Python 3.11.2 的基础镜像
compose.yaml         API 服务和 SQLite 命名卷
requirements.txt     空依赖清单
pyproject.toml       工程元数据和可选 pytest 发现配置
```
