# 实测报告与交付说明

日期：2026-12-01
范围：管理员重置演示后「发号 / 收评语」流程缺陷的修复核对，以及交评语/改派/重置交错实测。

## 0. 本次修复的问题与方案

### 缺陷现象

管理员 `POST /api/admin/reset` 恢复演示时，旧实现把 `counters` 整张表删掉并把指派号计数器
重置回 16，随后重新播种的 16 条指派重新占用 `A-0001…A-0016`。于是：

- 评委拿着重置**前一轮**发的指派号（如 `A-0002`）来交评语时，该号恰好被新一轮的另一条
  指派复用——评语会写到**新一轮的片子**上（串轮）；
- 重置前发过、但新一轮没用到的号（如改派新发的 `A-0017…`）行已被删除，交评语只能得到
  语义错误的 404，无法表达「号曾经发过、已随轮次作废」。

### 修复设计（轮次 + 永久指派号台账）

1. 新增 `assignment_ledger(seq PK, assignment_id UNIQUE, round_id, issued_at)`：
   **只要发过的指派号就永久登记，重置不清除**。发号统一走 `db.next_assignment_id()`，
   序号只取台账 `max(seq)+1`，恢复演示、手工派片、改派新建都不可能重发历史号。
2. `assignments` 增加 `round_id`；`meta.current_round` 记录当前轮次，每次重置 +1。
   交评语的条件更新钉住 `id AND status='pending' AND round_id=?`，
   **评语只能写进指派原属的那一轮**。
3. 重置在单个 `BEGIN IMMEDIATE` 事务内：轮次 +1 → 清业务表（不清台账/轮次 meta）→
   重新播种并经台账发 16 个全新号；任何一步失败整体回滚。
4. 交评语端点按台账区分两种「查无此行」：台账有记录 → `410 assignment_round_reset`；
   台账无记录（从未发过）→ `404 assignment_not_found`。判定只依赖磁盘上的台账，重启不变。
5. v1 → v2 启动迁移：旧库自动补 `round_id` 列（老行归第 1 轮、状态一行不动），
   现存指派号与旧 `counters('assignment')` 高水位（含中间空号）全部回填台账，
   升级后新建指派从高水位之后发号。

## 1. 测试环境

| 项 | 实际值 |
| --- | --- |
| OS | Linux 6.8（Debian 12 用户态），无 sudo |
| Python | 3.11.2 |
| SQLite（标准库） | 3.40.1（部分索引/WAL/ALTER TABLE 支持） |
| 运行依赖（`requirements.txt` 钉版） | fastapi 0.115.6、uvicorn[standard] 0.34.0、pydantic 2.10.4 |
| 测试依赖 | pytest、httpx（沙箱无 venv/pip，经 `get-pip.py --target=/tmp/pylibs` 装入隔离目录，未污染系统站点） |
| Docker | **本沙箱无 docker/podman 二进制与守护进程**，无法实际执行 `docker compose up`；已用与 Dockerfile 完全相同的 uvicorn CMD + 独立数据目录做等价实测 |

`docker-compose.yml` 已通过 YAML 解析校验：服务 `festival-api`、端口 `8000:8000`、
命名卷 `festival-judge-data:/data`、`SEED_DEMO=1`、`ALLOW_RESET=1`、build context `.` 均正确。

## 2. 自动化测试：333 个用例全部通过

命令：`PYTHONPATH=/tmp/pylibs:/workspace python3 -m pytest tests/ -q`

```
333 passed, 3 warnings in ~7.7s
```

| 文件 | 覆盖 |
| --- | --- |
| `tests/test_solver.py`（303） | 演示种子最优解与暴力 oracle 一致（R=1）；300 个随机实例求解器 vs 暴力穷举对拍；边界与确定性 |
| `tests/test_api.py`（17） | 快照/种子、交评语 200/409/422/404、dry-run、J6 改派全流程、废号 410、新号交评、不可行保留原分工、限额、手工指派约束、两轮改派新号规则、重置与 403 |
| `tests/test_interleave.py`（3） | 顺序交错（oracle 对拍）；关键任务先交→排不齐→原分工保留；**真实 uvicorn 上 6 线程交评 vs 改派竞态**（已改为按重置后动态取号） |
| `tests/test_reset_rounds.py`（10，本次新增） | 见下 |

新增的重置轮次用例：

- `test_reset_issues_brand_new_ids_and_keeps_demo_shape`：重置后 16 条全是新号（A-0024…A-0039）、
  轮次戳正确、演示分工结构与 J6 两条已交评语恢复、改派审计清空；
- `test_manual_and_reassignment_creates_never_reuse_after_reset`：手工派片与改派新建都接续高水位发新号；
- `test_multiple_resets_keep_advancing_ids`：连续三次重置，轮次 2/3/4，号零重复；
- `test_old_numbers_return_410_and_unknown_numbers_404_after_reset`：旧轮次各形态号（pending/revoked/
  改派新发/已交）重置后交评语一律 410 `assignment_round_reset`，从未发过的号 404，新轮号 200；
- `test_410_and_404_survive_restart`：重新 `init_db` 模拟进程重启后 410/404/200 判定不变；
- `test_review_never_crosses_rounds`：同 (片,评委) 跨轮由新号承担，旧号无法把评语串到新轮行；
- `test_failed_reset_rolls_back_everything`：monkeypatch 让重新播种抛错，轮次/指派集合/评语/
  J6 活跃状态/台账快照全部保持重置前，故障排除后重置仍成功；
- `test_concurrent_review_vs_reset_is_serialized`：真实 uvicorn 上 6 线程交评与重置并发，
  写锁串行，先交成的评语随旧轮被清（旧号之后 410），新轮行干净无串轮评语；
- `test_upgrade_backfills_ledger_and_keeps_existing_status` /
  `test_upgrade_without_counter_still_backfills_existing_ids`：白盒构造 v1 库（含/不含旧计数器），
  迁移后原状态保留、高水位内号全部登记、升级后新号从高水位之后发放、再重置旧号全 410。

## 3. 端到端实测（真实 uvicorn 子进程，等价容器 CMD）

### 3.1 全量交错脚本 `scripts/live_interleave_check.py`：34/34 通过

```
================ 实测汇总 ================
通过 34/34
```

五个阶段（脚本内号均按重置后的当前状态动态获取，不再硬编码）：

- Phase 0：`GET /docs` Swagger UI 200，OpenAPI 含全部关键路径；
- Phase 1：先交 J3/F03 评语再改派 J6，最小撤销数与暴力 oracle 一致；被撤号 410、新号 200；
- Phase 2：J5/F05 先交 → 改派 409 infeasible，原分工不动、原号仍可交评；
- Phase 3：6 个 J6 未交号并发交评 vs 同时改派，结局全部自洽（实测一次为 2 先交成 / 4 撞 410），
  种子两条 J6 评语始终保留；
- **Phase 4 重置发新号**：轮次 +1；16 个新号与历史号零重叠；新行全部盖新轮 `round_id`；
  重置前旧号交评语 → `410 assignment_round_reset`；从未发过的 A-9999 → 404；新轮 pending 号 → 200；
- **Phase 5 重启持久化**：同一数据库文件上启动第二个 uvicorn 进程，轮次保持，
  旧号仍 410、未知号仍 404、当前轮号交评 200。

### 3.2 重置失败回滚专项（真实 HTTP，故障注入）

独立脚本在 uvicorn 运行期注入「重新播种阶段抛 `RuntimeError`」：

```
[before] round=1 assignments=23 reassignments=1 J6_active=0 review_on=A-0002
[failed reset] status = 500
  [PASS] 轮次不变
  [PASS] 指派集合不变
  [PASS] 指派数量不变
  [PASS] 改派审计不变
  [PASS] J6 活跃状态不变
  [PASS] 评语原样保留
  [PASS] 回滚后服务仍可正常交评语
  [PASS] 故障排除后重置成功
  [PASS] 成功重置发全新号
  [PASS] 成功重置恢复 16 条
RESET-FAILURE E2E: ALL PASS
```

### 3.3 Compose 等价两启持久卷实测：16/16 通过

以独立目录模拟命名卷 `festival-judge-data:/data`，用 Dockerfile 同款
`uvicorn app.main:app --host 127.0.0.1 --port <port>` 两度启动（首次空卷播种 → 停进程 →
同卷重启）。关键结果：

- 首次播种 16 条、轮次 1、号 A-0001…A-0016；改派新发 A-0017…A-0023；
- 重置 → 轮次 2、16 个全新号 A-0024…A-0040 之前；旧号 410、A-9999 404、新号 200；
- **重启后**：轮次仍为 2，第一轮旧号与 A-0017 仍 410、A-9999 仍 404、当前轮号 200；
- 重启后再重置 → 轮次 3、A-0040…A-0055，第 2 轮号在第 3 轮交评语 410。

### 3.4 物理 schema 抽查（全新库）

```
tables: assignment_ledger, assignments, counters, films, judge_films, judges,
        meta, reassignments, ux_assignments_active_pair, ix_*
assignments columns: id, film_id, judge_id, status, round_id, review_text, score,
                     created_at, submitted_at, revoked_at, revoke_reason, reassignment_id
assignment_ledger columns: seq, assignment_id, round_id, issued_at
fresh seed: ledger 16 行 (1,A-0001,1)…；current_round=1；counters 无 assignment 行
```

`scripts/evaluate_seed.py` 复跑：求解器最优解与暴力 oracle 仍 MATCH（R=1），verify 无问题。

## 4. 交付物与改动文件

```
app/db.py     schema v2（assignment_ledger 表、assignments.round_id）、
              next_assignment_id / assignment_was_issued / 轮次读写、
              v1→v2 迁移 _migrate_legacy_db、init_db 升级入口
app/seed.py   演示指派改为经台账发号（空库首播仍是 A-0001…A-0016）；
              reset_to_demo 保留台账、轮次 +1、事务内重新播种
app/main.py   交评语 410/404 台账判定 + round_id 条件更新；手工派片/改派经台账发号；
              重置响应带 round 与新号清单；快照带 current_round；首页演示说明更新
tests/test_reset_rounds.py  新增 10 个轮次/迁移/回滚/竞态用例
tests/test_interleave.py    竞态用例改为动态取号并修正重置后 J6 已交数断言
scripts/live_interleave_check.py  动态取号改造 + 新增 Phase 4/5（重置发号、重启持久化）
README.md     缺陷语义、API、数据模型、迁移与演示脚本文档更新
```

## 5. 余项与已知限制

1. **未在本沙箱实际执行 `docker compose up`**：环境无 Docker 守护进程。已完成的等价验证：
   compose YAML 解析通过；钉版依赖装入隔离目录可正常导入；以 Dockerfile 同款 uvicorn CMD
   完成 34 项交错实测、重置失败回滚专项与两启持久卷 16 项实测。在有 Docker 的机器上
   `docker compose up --build` 后打开 `http://localhost:8000/docs` 即可按 README 演示。
2. 旧版库为平滑升级：迁移只增列/增表/回填台账，不删改任何业务行；升级后第一轮的历史号
   全部视为已用过，不会与升级后新发号冲突。
3. 服务仍为单进程 + SQLite（WAL）；所有写路径走同一 `BEGIN IMMEDIATE`，多 worker 部署需
   保持同一数据库文件或迁移 Postgres。
4. 未做身份认证；生产建议 `ALLOW_RESET=0` 并在网关加鉴权。
5. 工作区改动未创建 git 提交（按约定仅在用户要求时提交）。
