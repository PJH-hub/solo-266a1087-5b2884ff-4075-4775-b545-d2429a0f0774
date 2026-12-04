# 重启自动续跑修复报告（数据卷恢复）

任务：带原数据卷重启后，排查到一半的 CI 任务一直显示 `running`。本次修复实现
**重启后自动续跑**：沿用原任务号与原试跑上限，接着做未完成步骤；已落盘的试跑
记录与判定继续有效；已登记但结果未落盘的试跑各占一次预算、标记为 `interrupted`
并按未判定处理；预算用尽时详情页仍列出已确认在原断言处失败的最短序列，并标明
单删验证是否完成。

## 1. 根因

原实现中：

- 后台 worker 只认领 `status='queued'` 的任务（`database.next_queued_job()`）。
  任务被认领时立即改成 `running`，随后整个最小化过程在一个 worker 线程内同步执行。
  容器/进程被强制停止（`docker compose kill`、`docker compose down`、宿主重启、
  `kill -9`）后，SQLite 里的任务永远停在 `running`，新进程的 worker 不会再碰它，
  详情页于是无限自动刷新“运行中”。
- 试跑记录在子进程**结束后**才 `INSERT`（`database.add_attempt`）。 kill 发生在
  试跑进行中时，这条试跑没有任何落盘痕迹；而预算计数 `Budget.used` 只存在于内存，
  重启后既不知道这条试跑、也无法把它计入预算。
- 最小化过程中的 `current`（已确认的最短前缀）只保存在内存；进程死亡后无法精确
  知道进行到哪一步。预算用尽分支还存在一个隐患：`_minimize` 内部重绑了局部
  `current`，调用方拿到的仍是原始前缀列表，会把“原始整串”误写成最短序列
  （本次一并修正为返回最后一个已确认可复现的列表）。

## 2. 修复内容

### `app/database.py` — 持久化登记、迁移、恢复对账

- `init_db()` 增加轻量迁移（`PRAGMA table_info` + `ALTER TABLE ADD COLUMN`），
  给旧库的 `jobs` 表补列：`checkpoint_json`、`recovery_info_json`、
  `restart_count`、`verification_complete`；并加 `(attempts.job_id, attempts.seq)`
  与 `jobs.status` 索引。**旧数据卷上的库无需手工迁移**，启动即升级。
- 新增试跑“先登记、后结算”：
  - `register_attempt(...)` 在启动子进程前插入一行 `verdict='pending'`
    （`target_ran=0`），持久化占用一个 `seq`/预算槽；
  - `complete_attempt(attempt_id, record)` 子进程结束后原地更新为最终判定。
  - 旧的 `add_attempt(...)` 保留，兼容直接写记录的调用/测试。
- 新增 `reconcile_pending_attempts(job_id=None)`：启动时把所有残留 `pending`
  行更新为 `interrupted`（`target_ran=0`、指纹清空、`output` 写入中文恢复说明，
  含 seq/阶段/序列），幂等。
- 新增 `list_running_jobs()`、`count_attempts()`、`save_checkpoint()`、
  `annotate_recovery()`。

### `app/engine.py` — 可恢复的状态机

- 新判定 `interrupted` 归入 `UNDETERMINED`，与 `crashed/timeout/target_not_run`
  一样不参与删减决策；`pending` 仅表示在途。
- `run_attempt()` 改为登记→执行→结算；任何启动/解析异常都落成 `crashed` 记录，
  不再让在途行悬挂。
- 新增 `startup_recover()`：worker 启动时
  1. 全局对账 `pending → interrupted`；
  2. 找出所有 `running` 任务，按任务统计中断条数、已落盘条数、原上限与剩余预算，
     写入 `recovery_info_json` 并令 `restart_count += 1`；
  3. 返回待续跑任务 id。
- 新增 `run_job(job_id)`（`process_job(row)` 变为其薄封装，原有自测调用不变），
  续跑规则：
  - **预算重建**：`Budget(limit=job.max_attempts, used=COUNT(attempts))`。
    每条试跑行（含 `interrupted`）都对应一次已消耗预算；上限始终取任务原值，
    不新建任务、不改号。新试跑的 `seq = budget.used`，编号接续。
  - **基线阶段**：优先复用已落盘的决定性基线记录（`reproduced/not_reproduced`）；
    只有未取得决定性结果时才按“基线最多 3 次”的余量补跑。
  - **进度检查点**：每接受一次删减、每完成一个单删验证项，都把
    `{stage, current, shortest_prefixes, verify_items, ...}` 写入
    `checkpoint_json`，并增量写 `verification_json` 与 `shortest_json`。
    重启后从检查点精确继续；检查点不存在（旧版本库）时，通过重放
    `attempts` 记录重建 `current` 与已完成的验证项。
  - **判定复用**：续跑最小化时，把已落盘的决定性判定按“序列”建缓存；
    同一序列已有 `reproduced/not_reproduced` 判定就直接沿用，不再花预算重跑
    （未判定/中断记录不命中缓存，按原重试策略补跑）。全新任务的执行路径与
    原版完全一致，试跑条数不变（原有 14 个自测全部保持通过）。
  - **预算用尽**：最小化阶段预算耗尽时，返回的是“最后一个已被 reproduced
    试跑确认的前缀列表”，写入 `shortest_json`，任务置 `budget_exhausted`，
    `verification_complete=0`，说明文字明确“单删验证未完成”；验证阶段预算不足
    的剩余项写 `verdict='skipped_budget'`。
  - **验证完成标记**：所有保留前置的单删都得到 `not_reproduced` 才置
    `verification_complete=1` 与任务 `reproduced`；否则 `budget_exhausted`
    并在 note 中列出 skipped/undetermined/仍复现的项。
  - 每个任务的试跑工作根目录改为 `<DB所在目录>/workdirs/job<id>/`，在
    Compose 中即卷内 `/data/workdirs/job<id>/`（此前临时目录落在容器 `/tmp`，
    与 README“工作目录保存在卷里”的描述不符，一并修正）。

### `app/web.py` / 模板 — 页面与 worker 接线

- worker 线程启动后先执行 `engine.startup_recover()` 并串行续跑所有残留
  `running` 任务，再进入原有 `queued` 队列循环；恢复过程的异常不会杀死 worker。
- `_job_view` 解析 `checkpoint_json/recovery_info_json`，并暴露
  `verification_complete/restart_count`。
- 新增 Jinja 过滤器 `verdict_label`（中文判定说明）、`phase_label`。
- `templates/job.html`：
  - 顶部绿色**恢复横幅**：第几次恢复、已落盘条数、中断登记条数、原上限、
    剩余预算、“任务号/上限/记录不变”说明；标题旁加“已续跑 ×N”徽章；
  - 最短序列块增加状态徽章：`reproduced` → “已确认 · 逐项验证完成”；
    `budget_exhausted` → “预算用尽 · 已确认最短”，并说明这是耗尽前已确认的
    最短序列；
  - 逐项验证卡片始终渲染，标题处显示“单删验证已完成（N/N）”或
    “单删验证未完成（已记录 N 项）/ 尚未开始”；无记录时给出说明；
  - 试跑记录表新增 `interrupted/pending/skipped_budget` 图例、中文判定与阶段
    说明、中断行耗时显示 `—`。
- `templates/base.html` 增加 `interrupted`（橙色）、`pending`（蓝色脉冲）、
  `recovered-resume`、`badge-ok/badge-warn`、`recovery-banner` 样式。
- `templates/index.html` 历史任务状态列增加“续跑 ×N”标记。

### 测试

- 新增 `selftests/test_recovery.py`（7 个用例）：
  1. `pending` 登记行对账为 `interrupted` 且行保留、输出含恢复说明、对账幂等；
  2. 模拟首条基线在途被杀 → `startup_recover`  annotate → `run_job` 续跑：
     任务号/上限不变、seq1 为 interrupted、seq2 接续为基线 reproduced、
     最终 `reproduced`、最短序列正确、预算行数 ≤ 上限、横幅数据正确；
  3. **旧版本库**（无 checkpoint、3 条记录、任务 running）重放记录续跑成功；
  4. 旧库在最小化最后一遍已完成、验证未开始时被杀 → 复用已落盘判定，
     只补 2 条验证试跑（共 7 行）；
  5. 验证进行中（1 项已持久化 + 第 2 条 pending）被杀 → 检查点精确续跑，
     已完成验证项复用，pending 转 interrupted，最终 8 行；
  6. 真实样例树 `max_attempts=4` 经 HTTP+worker 跑到 `budget_exhausted`：
     `shortest_json` 恰为 `test_04→test_05→目标`，页面含
     “预算用尽 · 已确认最短”“单删验证未完成”，恰 4 条试跑；
  7. 恢复横幅在任务页正确渲染（含“重启后自动续跑”“续跑 ×1”“2/2”）。
- 原 14 个自测**全部不改断言保持通过**；全套现为 **21 个测试**，连续多次运行稳定。

## 3. 用 Docker Compose 复现（标准路径）

```bash
cd /workspace
docker compose up --build          # 打开 http://localhost:8000
```

按 README“跟着样例点一遍”提交 5 个前置 + 目标 `test_06_...`、上限 40 的任务。

制造“带原数据卷重启”并观察自动续跑（两种方式）：

- 中途强制停止：另开终端执行 `docker compose kill minimizer`（等价 `kill -9`；
  若想更接近“停止后重启”也可用 `docker compose stop` 后 `docker compose start`）。
  此时任务在卷 `minimizer-data` 的 `/data/minimizer.db` 中保持 `running`；
  若杀在试跑窗口内，`attempts` 表会留 `pending` 行。
- 再次 `docker compose up -d`（或 `docker compose restart`）。新进程 worker
  启动时自动对账并续跑；打开**原任务页** `http://localhost:8000/jobs/<原任务号>`
  即可看到绿色恢复横幅、`interrupted` 记录（若有）、接续的试跑、最终
  `reproduced` 与“单删验证已完成（2/2）”。任务号与上限不变。

预算用尽演示：新建任务把“试跑次数上限”填 `4` 提交。任务在第 4 次试跑后
`budget_exhausted`，原任务页仍列出已确认最短序列
`test_04_bootstraps_environment → test_05_creates_account →
test_06_billing_report_has_no_account`（第 4 次试跑正是该序列的 reproduced），
并明确标注“单删验证未完成 / 尚未开始”。

> 本修复未改动 `docker-compose.yml` / `Dockerfile` 的运行方式；Compose 文件已用
> Docker Compose v2.32.4 客户端 `docker compose config` 校验通过
> （证据：`docs/evidence/docker-compose-config.txt`）。

## 4. 验证结果（本沙箱实际执行）

说明：当前执行环境是 unprivileged 容器（uid 1000、无 sudo/root、无
`/var/run/docker.sock`、`unshare -U` 被拒、无 dockerd/podman），**无法在此
运行 Docker 守护进程**，因此未能在本机执行 `docker compose up`。作为等价验证，
我用镜像内完全相同的运行时与启动命令（Python 3.11 + 同款 Flask 3.1.3 /
gunicorn 27.0.1，`gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 8
--timeout 120 wsgi:app`，gthread worker）对持久化“卷”目录做了真实
`SIGKILL` 进程组 + 同库重启的端到端演练；Compose 配置另行用官方 CLI 校验。

- 自测：`python -m unittest discover -s selftests -t .` → **Ran 21 tests OK**
  （连续 3 次全套 + 3 次恢复模块均通过）。 transcript：
  `docs/evidence/selftest-output.txt`。
- 端到端恢复演练脚本：`docs/evidence/run_demo.py`（可在同类环境重跑），
  控制台记录 `docs/evidence/run-console-final.log`，**3 个场景共 25 项页面/数据库
  断言全部 PASS**：
  - **场景 A（原卷升级）**：用 `git archive HEAD` 取出**修复前原版代码**启动、
    提交样例任务、在落盘 3 条试跑（基线+2 次删减）后 `kill -9` 进程组；
    重启**修复后代码**、指向同一数据目录 → 自动迁移旧库、重放记录续跑至
    `reproduced`，原任务页 7/7 检查通过
    （`db-A-before-restart.txt` 为旧 schema + `running` 现场，
    `A-job-page.html` / `A-checks.json` 为恢复后页面与断言）。
  - **场景 B（在途登记中断）**：修复后代码跑任务，监视器抓到 `verdict='pending'`
    的 seq1 基线登记行即 `kill -9`；杀后库中确认为唯一 `pending` 行
    （`B-before-restart.json`）；同卷重启 → 该行对账为 `interrupted`（seq1，
    占 1 次预算），seq2 接续基线 reproduced，最终 9 条记录、`reproduced`、
    验证 2/2，页面 11/11 检查通过（`B-job-page.html`、`B-checks.json`、
    `db-B-after-recovery.txt`）。
  - **场景 C（预算用尽页面）**：上限 4 → `budget_exhausted`，`shortest_json`
    恰为 `[test_04, test_05, 目标]`，页面显示“预算用尽 · 已确认最短”与
    “单删验证未完成”，恰 4 条试跑，7/7 检查通过（`C-job-page.html`、
    `C-checks.json`、`db-C-budget-final.txt`）。
- Compose 同款冒烟：`docs/evidence/compose_like_smoke.sh` 以 Compose 相同的
  端口 8000、gunicorn 参数与环境变量（仅 `DDM_DB_PATH` 换成本地卷目录）启动，
  健康检查 `GET / → 200`（与 compose healthcheck 一致），任务 #1 完整跑到
  `reproduced`（8 条试跑），工作目录确认落在卷目录 `workdirs/` 下
  （`compose-like-job-page.html`、`compose-like-server.log`）。
- `docker compose config` 渲染/校验通过：`docs/evidence/docker-compose-config.txt`。

## 5. 未完成事项 / 已知限制

1. **未在本环境真正执行 `docker compose up --build`**：沙箱无 Docker 守护进程、
   无 root 且禁用用户命名空间，无法启动 dockerd/rootless 运行时。镜像构建
   （`Dockerfile`）未实际 build；但依赖版本已在同版本 Python 3.11 上安装并运行，
   `COPY` 路径与启动命令均与本地验证一致，Compose 配置通过校验。在有 Docker 的
   环境按第 3 节即可复现；建议评审方在目标环境跑一次
   `docker compose up --build` 与 `docker compose kill/up` 恢复演练。
2. 未做浏览器人工/截图验证；页面正确性由 Flask test client 断言 + 真实 gunicorn
   返回的 HTML 关键内容断言覆盖（证据 HTML 已存档，可直接用浏览器打开查看）。
3. 恢复为**单 worker 串行**设计内的启动恢复：若未来改成多 gunicorn worker/多副本，
   需要把“启动对账 + running 任务认领”改为带租约的原子队列，避免多个进程同时
   续跑同一任务（当前 Compose 固定 `--workers 1`，README 已声明该边界）。
4. 中断行的判定是“未判定”，续跑时对在途候选会按既有重试策略补跑；若任务上限
   极小（例如 1–2），中断占槽后可能直接进入 `inconclusive/budget_exhausted`，
   页面会如实说明；这是“每条登记各占一次预算”规则的预期结果。
5. 演示证据中的脚本/HTML/数据库转储保存在 `docs/evidence/`；其中
   `run_demo.py` 使用 `/tmp/ddm-demo` 路径与 8011–8014 端口，仅用于本次
   验证复现，不属于应用运行时。
