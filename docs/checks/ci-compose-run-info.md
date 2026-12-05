# compose 路径运行记录（CI 真实 Docker）

本文件记录 2151 交付中 docker compose 路径的唯一一次真实运行，用于核对 AC1。所有数值取自 GitHub Actions 该次运行的 API 与原始日志，未做改写。

## 运行标识

| 项 | 值 |
| --- | --- |
| 仓库 | https://github.com/liaoyuqing/clawhunt-2151-gateway-fault-injection |
| Workflow | `e2e`（`.github/workflows/e2e.yml`，workflow id 441578098） |
| Run URL | https://github.com/liaoyuqing/clawhunt-2151-gateway-fault-injection/actions/runs/47463874100 |
| run id | 47463874100 |
| run number | 2 |
| attempt | 1 |
| 事件 | push 到 main |
| head commit | 818e102256dbcbeb674e3de1248e4cfb1c37adeb |
| job | `compose-e2e`，结论 success（`unit` job 同次亦 success） |
| 开始（UTC） | 2026-12-05T01:50:19Z |
| 结束（UTC） | 2026-12-05T01:51:13Z |

## 运行环境

| 项 | 值 |
| --- | --- |
| 运行器 | GitHub 托管 `ubuntu-latest`（标签 ubuntu-latest，镜像 ubuntu-26.04） |
| 操作系统 | Ubuntu 26.04.1 LTS |
| 运行器镜像版本 | 20261129.15.1 |
| 容器内 Python | 3.11.18（`/usr/local/bin/python`） |
| pytest | 8.4.2（容器内 plugins: anyio 4.16.0, timeout 2.4.0） |
| PostgreSQL 容器 | `postgres:16-alpine`（compose 服务 postgres） |
| Redis 容器 | `redis:7-alpine`（compose 服务 redis） |
| 应用镜像 | `clawhunt-2151:local`（由仓库 Dockerfile 在本 job 内 build） |

## 执行命令（与 README 第 3 节一致）

```bash
docker compose -f docker-compose.yml config -q
docker compose -f docker-compose.yml build
mkdir -p docs/checks
docker compose -f docker-compose.yml up --abort-on-container-exit --exit-code-from e2e --attach e2e
docker compose -f docker-compose.yml logs --no-color > docs/checks/docker-compose.log || true
```

## 起栈与结果

| 步骤 | 结论 | 关键日志 |
| --- | --- | --- |
| Validate compose file | success | `docker compose config -q` 无输出即通过 |
| Build images | success | `Image clawhunt-2151:local Built`（4 个服务复用同一镜像） |
| Run end-to-end scenarios | success | 见下 |
| Collect compose logs | success | 生成 `docker-compose.log` |
| Upload evidence | success | artifact `checks`（14156 字节，10 个文件） |

容器健康流转（原文节选）：

```text
Container clawhunt-2151-postgres-1 Started
Container clawhunt-2151-postgres-1 Healthy
Container clawhunt-2151-redis-1 Healthy
Container clawhunt-2151-mock-primary-1 Healthy
Container clawhunt-2151-mock-backup-1 Healthy
Container clawhunt-2151-gateway-1 Healthy
Container clawhunt-2151-e2e-1 Starting
Container clawhunt-2151-e2e-1 Started
```

用例输出（原文节选）：

```text
e2e-1  | platform linux -- Python 3.11.18, pytest-8.4.2, pluggy-1.7.0 -- /usr/local/bin/python
e2e-1  | configfile: pytest.ini
e2e-1  | collecting ... collected 16 items
e2e-1  | tests/e2e/test_scenarios.py::test_s01_normal_call PASSED                 [  6%]
e2e-1  | tests/e2e/test_scenarios.py::test_s07_masking_round_trip PASSED          [ 43%]
e2e-1  | tests/e2e/test_scenarios.py::test_s16_stream_normal PASSED               [100%]
e2e-1  | [scenario-matrix] docs/checks/scenario-matrix.md (16/16 passed)
e2e-1  | -------------- generated xml file: /app/docs/checks/junit-e2e.xml --------------
e2e-1  | ============================== 16 passed in 5.64s ==============================
 Compose Stopping Aborting on container exit...
e2e-1 exited with code 0
```

- e2e 容器退出码：**0**
- 用例：**16 passed**，无 failed / error / skipped
- 矩阵（容器内生成，运行模式 docker-compose）：16/16，必测 16/16

## 本目录下由该次运行产生的文件

| 文件 | 来源 | 说明 |
| --- | --- | --- |
| `ci-compose-run-raw.log` | Actions 运行日志（`GET /actions/runs/47463874100/logs` 的 `0_compose-e2e.txt`） | job 全量日志，去掉行首时间戳与 ANSI 颜色，其余原样 |
| `ci-compose-docker-compose.log` | `docker compose logs --no-color` | 五个容器的完整日志，含 PostgreSQL 初始化与 Redis 启动 |
| `ci-compose-scenario-matrix.md` | e2e 容器内 pytest 插件 | 矩阵 Markdown，头部 `运行模式：docker-compose`、`16/16` |
| `ci-compose-scenario-matrix.json` | 同上 | 矩阵机读版（`mode: docker-compose`、`passed: 16`） |
| `ci-compose-junit-e2e.xml` | e2e 容器内 pytest | `tests="16" errors="0" failures="0" skipped="0"`，`hostname` 为容器 ID |

## 与本机路径的关系

本机 Windows 构建机没有 Docker 守护进程，因此 compose 路径由 CI 承担；本机另用 `scripts/e2e_local.py`（uvicorn 子进程 + PostgreSQL 16.16 + Redis 7.2.14）跑同一套 `tests/e2e` 16 条用例，证据为 `docs/checks/pytest-e2e.log`、`scenario-matrix.md`（运行模式 local-uvicorn）。两条路径共用同一份 `gateway/`、`mock_vendor/` 代码与同一份用例文件，差异只在编排方式与连接串。
