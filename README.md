# GSB 两笔 CI 仿真作业 · 单浮动席位演练

两笔样例 CI 作业共用**一个**浮动许可席位。值班员在网页上提交作业、观察租期与占席情况，并可以让本地许可服务故意延迟某笔续签的答复。

## 快速开始

```bash
docker compose up --build
# 打开 http://localhost:5000        (演练网页)
# 许可服务 API                      http://localhost:5001/state
```

```bash
docker compose down            # 停止
docker compose down -v         # 停止并清空租约/作业数据
```

## 演练步骤

1. **正常交接**：提交一笔作业（主进程 8s，子进程再滞留 6s）。主进程退出后子进程仍在跑；网页会显示「全部进程退出=否、席位仍被占」，直到子进程真正退出才释放席位。此时再提交第二笔，它才能拿到席位。
2. **续签迟到**：先提交一笔 30s 的作业，等它进入「运行中」，把「延迟秒数」设为大于租期（默认租期 10s，例如 16s），点「设置延迟答复」。
   - 续签请求在到期前发出，答复被压住；作业继续用**原租期**跑。
   - 租期一到立即进入「停工中」，主/子进程被要求退出（子进程忽略优雅信号，宽限期后强制结束）。
   - 迟到答复到达时：如实复核模式判为 `expired_before_answer`（拒签）；即使用「伪造迟到批准」模式，客户端也会判 `granted_after_lease_expired`。**两种情况下作业都不会恢复、租期也不会延长**。
3. **提前停工**：作业运行中点「提前停工」。租约被显式作废，但席位要等主/子进程全部退出、且客户端确认 PID 已不存在后才释放。
4. **两笔排队**：连点两次提交，只有一笔能拿席，另一笔显示「等席位」，直到前一笔全部进程退出。

## 状态与结果含义

| 作业阶段 | 含义 |
|---|---|
| `waiting_seat` | 尚未拿到租约，未启动任何进程 |
| `running` | 持有租约，主/子进程运行中 |
| `stopping` | 租约到期/被判无效/人工停工，正在结束进程 |
| `finished` | 全部进程退出（并已尝试释放席位） |

| 运行结果 | 含义 |
|---|---|
| `completed` | 主进程和子进程都自然跑完 |
| `stopped_lease_expired` | 到期仍未确认续签，停工；迟到答复未恢复 |
| `stopped_by_operator` | 值班员提前停工 |
| `stopped_before_start` | 排队期间被取消，未启动进程 |

租约相关字段：`lease_seconds` 租期、`lease_expires_at` 到期时刻、`renewal_pending` 续签等待中、`renewal_last_result` 上次续签结论、`seat_released` 是否已释放。

## 关键规则

- **续签未确认时可在原租期继续跑**：续签请求发出后，只要原租期未到，作业继续运行；迟到答复不阻塞运行。
- **到期仍未续签就开始停工**：到期检查以许可服务为准（客户端用服务端时钟估算偏移），到期即停工。
- **迟到答复不得恢复**：许可服务在答复时复核；过期答复返回拒签并作废租约。客户端另有第二道防线：任何在过期之后才到达的（哪怕是“批准”）答复都会被丢弃并标记 `renewal_revoked`。
- **作废租约仍占席**：`revoked` 租约在显式释放前仍占席位，避免旧作业进程未退净时新作业抢到席位。
- **席位释放需凭证**：`/lease/<id>/release` 必须携带 `processes_gone=true`、被检查的 PID 列表与检查时间；worker 在释放前用 `/proc` 复核主/子 PID 均不存在（僵尸进程视为已退出）。
- **子进程可晚于主进程退出**：样例作业子进程 `start_new_session` 独立运行，天然晚于主进程退出；它收到 `SIGTERM` 会无视，停工阶段宽限期后升级 `SIGKILL`。

## 自测

```bash
python3 scripts/selftest.py          # 45 项端到端断言（真实服务 + 真实进程）
python3 scripts/container_smoke.py   # 按容器入口/环境变量拉起两服务并跑一笔作业
```

`selftest.py` 只用标准库 + Flask/requests（宿主上无需 Docker），四个演练场景：

- **A** 正常完成、子进程晚于主进程退出、席位交接顺序；
- **B1** 真实迟到答复按服务端复核判拒；
- **B2** 伪造迟到“批准”被客户端拒绝；
- **C** 人工提前停工、子进程滞留期间席位不放；
- **D** 两笔同时提交时席位严格串行。

## Docker 说明（本环境未实测）

本沙箱没有 Docker 守护进程/权限，因此 `docker compose up` 未在此处实际执行；已完成：

- `docker compose config` 解析通过（compose v5.8.1 二进制）；
- `container_smoke.py` 按镜像的 `CMD` 与环境变量（`LICENSE_URL`、`JOBS_DIR`、`REGISTRY_FILE`、`STOP_GRACE_SECONDS`、`LEASE_SECONDS`、`LICENSE_DB`）在宿主拉起同样两个服务并跑通提交→运行→释放；
- 两个 Dockerfile 的依赖、入口与 `/data` 卷路径已对齐 compose 文件。

**待补（有 Docker 的机器上）**：实际 `docker compose up --build`、容器间 `license` 服务名解析、卷持久化（重启后租约/作业列表保留）、容器内 PID 1 下的 `/proc` 复核与信号行为。见 `DELIVERY.md`。
