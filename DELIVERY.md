# 交付核对（DELIVERY）

日期：2026-12-02　仓库：`/workspace`　分支：`main`（未提交任何 commit）

## 1. 改动清单（git status）

```
新增  .dockerignore  .gitignore  Dockerfile.license  Dockerfile.web
      docker-compose.yml  requirements.txt  README.md
      gsb/license_service.py  gsb/app.py  gsb/worker.py  gsb/sim_job.py
      gsb/templates/index.html
      scripts/selftest.py  scripts/container_smoke.py
```

本环境没有 `dockerd`（PID 1 为 `docker-init`，无 socket、无 root、无 user namespace 权限），因此**没有改动/删除仓库既有文件**，也未提交。`docker compose` 用独立的 compose v5.8.1 二进制做静态校验。

## 2. 已实现的功能

1. **演练网页（Flask, `:5000`）**
   - 提交样例作业（主进程时长、子进程滞留时长、备注可调），可连续提交两笔。
   - 展示：浮动席位租期 / 剩余倒计时 / 占席作业 / 每笔作业阶段、主/子 PID 存活、全部进程是否退出、续签结论、停工原因、运行结果、事件时间线。
   - 操作：提前停工、仅在 PID 均消失后允许的“最终释放”、设置许可服务延迟答复（秒数/次数/形态）、重置（有活跃 worker 时拒绝）。
   - 每秒轮询 `/api/state`。

2. **本地浮动许可服务（Flask + SQLite, `:5001`）**
   - 单席位：`/lease/acquire` 被占时返回 409 并记录 `acquire_refused`。
   - 租约默认 10s（`LEASE_SECONDS` 可配），`/lease/<id>/renew` 只能在租期内获批并顺延一个完整租期。
   - **延迟答复**：`/admin/delay_renewal` 可让下一次（或 N 次）续签答复延迟指定秒数；答复到达时以服务端时钟复核租期，过期即返回 `expired_before_answer` 并把租约置为 `revoked`，之后无法续签、无法重新获批。
   - 演练模式 `grant_late`：故意伪造迟到的“批准”，用于验证客户端第二道防线。
   - **释放凭证**：`/lease/<id>/release` 要求 `processes_gone=true` + `pids_checked` + `verified_at`，否则 412。
   - 事件历史（`/state.history`）含 acquired / renewal_requested / renewal_granted / renewal_refused / late_grant_fabricated / revoked / released / acquire_refused 等。

3. **每笔作业一个真实 worker 进程（`gsb/worker.py`）**
   - 先拿租约再启动真实进程；未拿到租约时不启动任何进程。
   - 租期内提前 40% 发起续签；等待答复期间**继续用原租期运行**。
   - 本地到期即进入 `stopping`（先 SIGTERM 主/子进程，宽限 `STOP_GRACE_SECONDS`=8s 后 SIGKILL）；子进程收到 SIGTERM 会无视，因此宽限期真实生效。
   - 客户端第二道防线：任何 `answered_at >= 原到期时刻`（或本地已过期）的“批准”都记为 `granted_after_lease_expired` 并设 `renewal_revoked`，**不恢复、不延长**。
   - 释放席位前用 `/proc` 复核主/子 PID 均不存在（僵尸视为已退出）；释放被拒时不丢租约，页面提示人工处理。
   - 人工提前停工走同一套“等进程退出再释放”流程，并显式作废租约。

4. **样例作业（`gsb/sim_job.py`）**
   - 真正的两个 Linux 进程：主进程按 `exit_after` 退出；子进程 `start_new_session=True`，运行 `exit_after + linger` 秒后自行退出（晚于主进程），忽略 SIGTERM。

5. **部署**
   - `docker-compose.yml`：`license` + `web` 两服务、健康检查、`depends_on: service_healthy`、命名卷持久化 `/data`、端口 5000/5001。
   - 两个 Dockerfile 基于 `python:3.12-slim`，`CMD` 与 compose 环境变量一致。

6. **自测**
   - `scripts/selftest.py`：45 项断言，真实服务 + 真实 Linux 进程，4 组场景（A/B1/B2/C/D）。
   - `scripts/container_smoke.py`：按容器 `CMD` 与环境变量在宿主拉起两服务，经网页 API 提交→运行→释放，并校验页面可访问。

## 3. 实测结果（本机，2026-12-02）

### 3.1 端到端自测 `python3 scripts/selftest.py`

连续 4 次执行均 **45/45 PASS**（最后一次记录）：

| 场景 | 实测证据 |
|---|---|
| A 正常跑完 + 交接 | 主/子 PID 不同（真实进程）；主进程先退出、子进程后退出（`main_exited=…` < `child_exited=…`）；子进程未退出前席位未释放；第二笔 `acquire` 晚于第一笔 `released` |
| B1 真实迟到答复 | 续签在到期前请求（`requested < expires_at`），到期前保持 `running` 且 `renewal_pending=true`；到期即 `stopping`（`stop_requested_at >= expires_at`）；迟到答复判 `expired_before_answer`；租约未延长；服务端历史出现 `renewal_refused(expired_before_answer)`；结果 `stopped_lease_expired`，席位在两 PID 消失后释放 |
| B2 伪造迟到“批准” | 客户端判 `granted_after_lease_expired`，`renewal_revoked=true`，租约未延长，作业未恢复，结果 `stopped_lease_expired` |
| C 人工提前停工 | 停止后子进程仍存活；席位仍被该作业占用、排队作业拿不到；宽限期后 SIGKILL；进程消失才释放；排队作业随后正常 `completed` |
| D 两笔并发提交 | 只有一笔持有租约，另一笔 `waiting_seat` 且 `lease_id=null`；历史顺序严格为 `acquired→released→acquired→released` |

### 3.2 容器契约自测 `python3 scripts/container_smoke.py`

```
license:44267 web:40837 data:/tmp/gsb-container-smoke
job result: completed released: True
UI page served OK; container env contract OK
```

### 3.3 Compose 静态校验

`docker-compose-v5.8.1 config` → 退出码 0，解析出 `license`/`web` 两服务、镜像名、健康检查、卷与端口。

## 4. 待补项 / 已知限制

1. **未实际执行 `docker compose up --build`**（本环境无 Docker 守护进程与权限）。需在有 Docker 的机器上补测：镜像构建、容器间 `license` DNS 解析、容器 PID 1 下的 `/proc` 复核与信号/僵尸判定、命名卷跨重启持久化。
2. **容器内进程隔离**：`web` 容器给 worker/主/子进程发信号、读 `/proc` 均在容器 PID 命名空间内，逻辑已在宿主等价环境验证；但容器重启会杀掉 worker 进程，遗留租约需人工用「最终释放」或 `/admin/reset` 处理。
3. **worker 崩溃/被打断时的租约**：设计为不自动释放（宁可占席也不误放），页面会提示人工释放；未做自动回收。
4. **时间基准**：租约到期以许可服务时钟为准，客户端用一次 `/state` 往返估算偏移；极端网络抖动下可能有亚秒级误差（自测中未出现误判）。
5. **`/api/reconcile`** 已实现并在代码中可用，但网页未放置入口按钮；属可选运维接口。
6. **未提交 git**：按要求仅核对改动；仓库保持 `git status` 为未跟踪新文件。

## 5. 复核要点（逐条对照需求）

- [x] Flask 演练网页，可提交样例作业
- [x] 本地许可服务可延迟某笔续签答复（页面上可设置）
- [x] 样例启动真实 Linux 进程，子进程可晚于主进程退出
- [x] 续签未确认时可在原租期继续跑
- [x] 可提前停工（人工）
- [x] 到期未续签即停工
- [x] 迟到答复不得恢复（服务端复核 + 客户端拒绝双重）
- [x] 上一笔主/子进程全部退出后下一笔才拿席位（释放凭证 + 占席规则）
- [x] 网页显示租期、占席作业、运行结果
- [x] Docker Compose 启动（文件已就绪并静态校验，实际拉起待补）
