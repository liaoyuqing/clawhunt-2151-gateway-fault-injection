# 会员空间平台 · 网关故障注入 mock 厂商与端到端场景套件

面向「模型网关与 AI 复核队列」的独立测试件：一个 OpenAI 兼容的 **mock 厂商服务**、一份 **docker compose 拓扑**（网关 + PostgreSQL 16 + Redis + 2 个 mock 厂商）、16 条 **端到端场景**、CI 配置与 **场景 × 结果矩阵**。全部提示词与返回内容均为虚构数据，不含客户名称与真实个人信息。

- 仓库：https://github.com/liaoyuqing/clawhunt-2151-gateway-fault-injection
- 基线提交：`ad94cc63b146`（第 1 次提交，42 个文件，全部应用代码与用例）
- 第 2 次提交 `818e102256db` 仅把基线 sha 写进本行；第 3 次提交 `5237f046acf1` 新增 `docs/checks/ci-compose-*` 六个 compose 运行证据文件（返修取证）。
- 其后的提交只改本文件（说明与运行记录），代码与证据零改动。复核方式：GitHub API 的 `/repos/liaoyuqing/clawhunt-2151-gateway-fault-injection/compare/818e102256db...main` 文件列表只有 `README.md` 与 `docs/checks/ci-compose-*` 共 7 项，`gateway/`、`mock_vendor/`、`tests/`、`docker-compose.yml` 均不在其中。

## 1. 目录结构

```
.
├── docker-compose.yml          # postgres:16-alpine + redis:7-alpine + 2 mock + gateway + e2e
├── Dockerfile                  # 单一 Python 3.11 镜像，compose 各服务复用
├── requirements.txt            # 运行时依赖
├── requirements-dev.txt        # 测试与校验依赖
├── gateway/                    # 被测模型网关（FastAPI）
│   ├── main.py                 #   /v1/chat/completions 与 /admin/* 运维接口
│   ├── pipeline.py             #   重试、熔断、配额、脱敏、审计、流式编排
│   ├── upstream.py             #   OpenAI 兼容上游客户端与 Redis 熔断器
│   ├── masking.py              #   PII 令牌化、Redis 保管库、流式还原
│   ├── schema_repair.py        #   围栏/尾逗号/类型漂移的 JSON 修复
│   ├── models.py               #   审计表与配额策略表（SQLAlchemy 2）
│   ├── db.py / redis_client.py #   异步 PG / Redis 连接
│   └── config.py               #   GATEWAY_* 环境变量
├── mock_vendor/main.py         # 独立 mock 厂商（FastAPI，OpenAI 兼容）
├── tests/e2e/                  # 16 条端到端场景 + 矩阵插件
├── tests/unit/                 # 13 条单元测试
├── scripts/
│   ├── run_app.py              # 跨平台 uvicorn 启动器（Windows 选择 selector 事件循环）
│   ├── e2e_local.py            # 无 Docker 主机的等价一键运行器（实测入口）
│   ├── healthcheck.py          # compose 健康检查探针
│   └── validate_compose.py     # 无 Docker 时的 compose 静态校验
├── docs/checks/                # 测试日志、JUnit、矩阵、脱敏证据、环境版本
└── .github/workflows/e2e.yml   # CI：单元测试 + compose 全链路 + 证据上传
```

## 2. 依赖

- Python 3.11+
- Docker Engine + Docker Compose v2（推荐路径）
- PostgreSQL 16、Redis 7（无 Docker 的本机路径）
- Python 包见 `requirements.txt`（FastAPI 0.115 / uvicorn 0.34 / httpx 0.27 / SQLAlchemy 2.0 / psycopg 3.2 / redis 6+ / pydantic 2）
- 测试依赖见 `requirements-dev.txt`（pytest 8.2+ / pytest-timeout / PyYAML）

安装：

```bash
python -m pip install -r requirements.txt -r requirements-dev.txt
```

## 3. 一条命令跑完（Docker Compose）

```bash
docker compose up --build --abort-on-container-exit --exit-code-from e2e
```

compose 会先等 PostgreSQL、Redis、两台 mock 厂商与网关健康，再启动 `e2e` 容器执行 `pytest tests/e2e`；退出码由 e2e 容器决定，证据写入宿主目录 `docs/checks/`。

### 3.1 该命令的真实运行记录（CI，已执行）

本构建机没有 Docker 守护进程，因此上面这条命令改由仓库自带的 CI 任务 `compose-e2e` 在真实 Docker 中执行，本次交付附的就是那一次运行的原始输出。

| 项 | 值 |
| --- | --- |
| Workflow 运行 | https://github.com/liaoyuqing/clawhunt-2151-gateway-fault-injection/actions/runs/47463874100 |
| run id / run number | 47463874100 / 2 |
| 触发 | push 到 main（head commit `818e102256db`，即第 2 次提交；同一 workflow 在基线提交 `ad94cc63b146` 上的第 1 次运行 run id 47462913414 亦为 success） |
| Job | `compose-e2e`（`.github/workflows/e2e.yml`），结论 success |
| 运行器 | GitHub 托管 `ubuntu-latest`：Ubuntu 26.04.1 LTS，镜像 ubuntu-26.04 / 20261129.15.1 |
| 开始 / 结束（UTC） | 2026-12-05T01:50:19Z / 2026-12-05T01:51:13Z |
| 执行命令 | `docker compose -f docker-compose.yml config -q` → `build` → `up --abort-on-container-exit --exit-code-from e2e --attach e2e` |
| 起栈结果 | postgres-1、redis-1、mock-primary-1、mock-backup-1、gateway-1 均 Healthy，随后 e2e-1 Started |
| e2e 容器退出码 | `0`（日志原文 `e2e-1 exited with code 0`） |
| 用例结果 | `16 passed in 5.64s`，矩阵 `docs/checks/scenario-matrix.md (16/16 passed)` |

终端输出原文（节选，完整见 `docs/checks/ci-compose-run-raw.log`）：

```text
Container clawhunt-2151-postgres-1 Started
Container clawhunt-2151-redis-1 Healthy
Container clawhunt-2151-mock-primary-1 Healthy
Container clawhunt-2151-mock-backup-1 Healthy
Container clawhunt-2151-gateway-1 Healthy
Container clawhunt-2151-e2e-1 Started
e2e-1  | platform linux -- Python 3.11.18, pytest-8.4.2, pluggy-1.7.0 -- /usr/local/bin/python
e2e-1  | collecting ... collected 16 items
e2e-1  | tests/e2e/test_scenarios.py::test_s07_masking_round_trip PASSED          [ 43%]
e2e-1  | tests/e2e/test_scenarios.py::test_s16_stream_normal PASSED               [100%]
e2e-1  | [scenario-matrix] docs/checks/scenario-matrix.md (16/16 passed)
e2e-1  | ============================== 16 passed in 5.64s ==============================
 Compose Stopping Aborting on container exit...
e2e-1 exited with code 0
```

该次运行落盘的证据（均为 compose 路径产物，未做任何改写）：

- `docs/checks/ci-compose-run-raw.log`：`compose-e2e` 任务完整日志（去掉时间戳前缀与 ANSI 颜色），含 docker compose config、build、up、容器健康流转与 pytest 输出。
- `docs/checks/ci-compose-scenario-matrix.md`：e2e 容器在容器内生成的矩阵，头部为「运行模式：docker-compose」「16/16 passed」。
- `docs/checks/ci-compose-junit-e2e.xml`：该次运行的 JUnit 报告，`tests="16" errors="0" failures="0"`。
- `docs/checks/ci-compose-docker-compose.log`：`docker compose logs --no-color` 的完整容器日志（含 PostgreSQL 初始化、Redis 启动、网关与两台 mock 的健康探测）。

本地因无 Docker，同一拓扑另以 `scripts/validate_compose.py` 做 22 项静态校验（`docs/checks/compose-static-validation.txt`）；第 4 节的不依赖 Docker 的等价路径也可在本机复跑。

## 4. 无 Docker 主机的等价运行（本机实测路径）

准备可访问的 PostgreSQL 16 与 Redis，并导出连接串：

```bash
export E2E_DATABASE_URL="postgresql+psycopg://gw2151:local-dev-only@127.0.0.1:15433/gw2151_e2e"
export E2E_REDIS_URL="redis://127.0.0.1:6379/5"
python scripts/e2e_local.py
```

脚本会：创建目标库（不存在时）→ 启动 mock-primary、mock-backup、gateway 三个 uvicorn 子进程 → 等待 `/healthz` 与 `/readyz` → 执行 pytest → 退出时回收进程；日志写入 `docs/checks/`。Windows 下 psycopg 异步模式不能跑在 Proactor 事件循环上，`scripts/run_app.py` 会在 uvicorn 启动前切换到 selector 循环。

单独启动某个服务：

```bash
python scripts/run_app.py gateway.main:app --port 8000
python scripts/run_app.py mock_vendor.main:app --port 8081
```

## 5. 测试命令

```bash
# 端到端（16 条场景，需要 gateway 与两台 mock 已启动；用 compose 或 scripts/e2e_local.py）
python -m pytest tests/e2e -v --timeout=180 --junitxml=docs/checks/junit-e2e.xml

# 单元测试（不需要 PG/Redis/网络）
python -m pytest tests/unit -v --junitxml=docs/checks/junit-unit.xml

# compose 静态校验（无 Docker 环境）
python scripts/validate_compose.py
```

本机实测结果（`docs/checks/pytest-e2e.log`）：

```
collected 16 items
tests/e2e/test_scenarios.py::test_s01_normal_call PASSED
...
tests/e2e/test_scenarios.py::test_s16_stream_normal PASSED
[scenario-matrix] docs/checks/scenario-matrix.md (16/16 passed)
============================= 16 passed in 26.98s =============================
```

单元测试：`13 passed`（`docs/checks/pytest-unit.log`）。

## 6. 场景矩阵

完整矩阵（生成时间、耗时、断言摘要）由 `tests/e2e/conftest.py` 的 pytest 插件在会话结束时生成。两条运行路径各留一份：本机 `docs/checks/scenario-matrix.md` + `scenario-matrix.json`（运行模式 local-uvicorn），compose 路径 `docs/checks/ci-compose-scenario-matrix.md`（运行模式 docker-compose，即第 3.1 节那次 CI 运行）。

| 场景 | 名称 | 关键断言 |
| --- | --- | --- |
| S01 | 正常调用 | 200；provider=primary；attempts=1；usage 完整 |
| S02 | 重试后成功 | 前两次 500、第三次成功；attempts=3 |
| S03 | 熔断后走备用 | 主厂商熔断，切 backup；下一次跳过主厂商 |
| S04 | 全部失败 502 | 两家各 3 次；error.code=all_providers_failed |
| S05 | Schema 修复成功 | 围栏/尾逗号/字符串数字修复为合法 JSON |
| S06 | 配额超限 429 | 2 次/分钟；第 3 次 429 + Retry-After；上游零调用 |
| S07 | 脱敏往返 | mock 收到的请求体不含原值；响应已还原 |
| S08 | 流式首字超时 | 两家均延迟 3s；504 first_token_timeout |
| S09 | 客户端断开 | 读 2 块后断开；审计 client_disconnected |
| S10 | 全局开关停用 | 503 gateway_disabled；上游零调用；关闭后恢复 |
| S11 | 内容安全拦截 | 403 content_blocked；不重试、不切备用 |
| S12 | usage 缺失 | 网关估算并标记 estimated |
| S13 | 429 + Retry-After | 等待后重试成功；attempts=2 |
| S14 | 非法 JSON | 两家均坏 JSON；502；invalid_json |
| S15 | 流式中途断开 | 客户端收到 stream_interrupted 事件 |
| S16 | 流式正常 | SSE 连续输出并以 [DONE] 收尾 |

## 7. mock 厂商故障注入契约

请求头 `X-Mock-Scenario` 控制单次行为（网关按 provider 映射为 `X-Fault-Primary` / `X-Fault-Backup`，或统一用 `X-Mock-Scenario`）：

| 取值 | 行为 |
| --- | --- |
| `ok` / 缺省 | 正常 OpenAI 兼容补全 |
| `delay:1500` | 先延迟 1500 毫秒再正常返回 |
| `status:503` | 直接返回指定 HTTP 状态与错误体 |
| `rate-limit` | 每次 429 + `Retry-After: 1` |
| `rate-limit-once` | 仅首次 429，之后成功 |
| `retry-then-success` | 前两次 500，第三次成功 |
| `invalid-json` | 200 但响应体是截断 JSON |
| `content-block` | 400 `content_policy_violation` |
| `usage-missing` | 正常补全但无 `usage` 字段 |
| `schema-invalid` | 围栏 + 尾逗号 + 字符串数字的「不合格 JSON」 |
| `stream-slow-first` | 3 秒后才发首块 |
| `stream-slow` | 每 120ms 一块，块数足够客户端中途断开 |
| `stream-abort` | 发送 2 块后抛错断流 |
| `stream-ok` | 正常 SSE 流 |

辅助观测接口：`GET /mock/requests`（含原始请求体 `body_text`，用于脱敏断言）、`GET /mock/stats`、`POST /mock/reset`、`GET /healthz`、`GET /v1/models`。数据全部在进程内存，重启清零。

## 8. 脱敏往返证据

S07 使用虚构手机号 `13900001111` 与虚构邮箱 `wang.demo@example.com`，断言：

1. mock 厂商收到的原始请求体里 **不出现** 原值，只出现 `[[PII:PHONE:xxxxxxxx]]` / `[[PII:EMAIL:xxxxxxxx]]` 令牌；
2. 客户端拿到的响应中令牌已还原为原值；
3. 审计记录 `masked_count=2`。

实测快照见 `docs/checks/masking-roundtrip.json`（`mock_received_contains_phone`、`mock_received_contains_email` 均为 `false`）。本机日志中还可见网关发出的请求体片段（虚拟数据）。

## 9. CI

`.github/workflows/e2e.yml` 两个 job：

- `unit`：安装依赖后跑 `pytest tests/unit`；
- `compose-e2e`：`docker compose config -q` → `build` → `up --abort-on-container-exit --exit-code-from e2e` → 收集日志与 `docs/checks` 产物。

每次 push 都触发一次完整运行。以下是已核对的运行记录（按 commit 列出，`compose-e2e` 与 `unit` 两个 job 均 success）：

| 运行 | commit | 结论 | 关键输出 |
| --- | --- | --- | --- |
| [run 47543957221](https://github.com/liaoyuqing/clawhunt-2151-gateway-fault-injection/actions/runs/47543957221) | `5237f046acf1`（证据提交） | success | compose-e2e 16:46:37Z→16:47:24Z |
| [run 47463874100](https://github.com/liaoyuqing/clawhunt-2151-gateway-fault-injection/actions/runs/47463874100) | `818e102256db` | success | `e2e-1 exited with code 0`，`16 passed in 5.64s` |
| [run 47462913414](https://github.com/liaoyuqing/clawhunt-2151-gateway-fault-injection/actions/runs/47462913414) | `ad94cc63b146` | success | compose-e2e 与 unit 两个 job 均通过 |

run 47463874100 的原始日志与产物已归档到 `docs/checks/`（见 3.1 节）；后续每次提交后的运行结果可在仓库 Actions 页按 commit 对照。

## 10. 与相邻工单的 mock 对接点

- 本单 mock 是后续「模型网关重试/熔断」「AI 复核队列」等工单的**上游桩**：任何 OpenAI 兼容客户端把 base URL 指向 mock 的 `/v1` 即可对接，无需真实厂商密钥。
- 网关侧通过 `GATEWAY_PRIMARY_URL` / `GATEWAY_BACKUP_URL` 注入；故障场景由 `X-Fault-` 前缀头（按厂商名）透传为 `X-Mock-Scenario`，不改业务代码即可复现。
- 下游断言统一走 `/mock/requests` 的 `body_text` 与 `header_names`，可核对脱敏、重试次数与请求体形态。
- 审计与配额接口（`/admin/audit/{request_id}`、`/admin/quota/{org_id}`、`/admin/circuit/{provider}`）是后续「管理驾驶舱」工单的读模型对接点。

## 11. 已知限制

- 构建机无 Docker 守护进程：`docker compose up` 不在本机执行，改由 CI 的 `compose-e2e` job 在真实 Docker 中执行（run 47463874100，`e2e-1 exited with code 0`、`16 passed in 5.64s`，证据见 3.1 节与 `docs/checks/ci-compose-*`）；本机另以 `scripts/e2e_local.py`（uvicorn 子进程 + PostgreSQL 16.16 + Redis 7.2.14）跑同一套用例 16/16 通过，另加 `scripts/validate_compose.py` 的 22 项静态校验。三条路径共用同一套应用代码与断言。
- mock 为内存态、单进程，不做持久化与多副本一致性；仅用于测试环境。
- 脱敏覆盖手机号、邮箱、身份证号三类结构化 PII；姓名、地址等自由文本不在令牌化范围。
- 熔断、配额、开关状态存于 Redis，键统一带 `gw2151:` 前缀；多租户隔离依赖该前缀。
- 流式还原按 `[[PII:` 前缀做跨块缓冲，单块上限 40 字符；超长自由文本建议非流式路径。

## 12. 保密

仓库仅含虚构数据；不含客户名称、真实个人信息、真实密钥。运行期密钥只从环境变量读取，仓库内示例为测试用假值。
