# unittest 顺序依赖最小化排查台

一个 Flask 小工具，用来定位 CI 里那种“单跑能过、跟在一串用例后就失败”的
**测试顺序依赖（test-order pollution）**问题，并自动找出最短复现序列。

## 它做什么

1. 在网页上从本地测试树发现的 unittest 用例中选择**目标用例**和一组
   **前置用例**，前置可调整相对顺序，并填写**试跑次数上限**与单次超时。
2. 先按给定的**原顺序**整串试跑，确认目标用例在它原本的断言处失败
   （记录失败断言指纹：源文件行号 + 异常类型 + 断言消息）。
3. 确认复现后，在**保持相对顺序**的前提下逐个删减前置用例（delta-debugging
   风格），只删除仍能复现的前置，直到找不到可删项，得到最短复现序列。
4. 对最短序列中**保留的每个前置逐项单删**试跑：只有所有单删都确认
   “未复现”，任务才标记为 `reproduced`（即已逐项验证，每个前置都必要）。
5. 网页列出全部试跑记录（含每次的序列、判定、耗时、临时工作目录、完整
   输出）和找到的最短复现序列。

### 每次试跑的隔离与判定规则

- 每次试跑都启动**全新的 Python 解释器进程**（`python -I`，隔离模式），
  并在**新建的临时工作目录**中执行；同一次试跑的前置与目标在**同一个进程**
  内按顺序跑完。
- 判定分五类，只有第一类算“复现”：

| 判定 | 含义 |
| --- | --- |
| `reproduced` | 目标执行了，且在与基线**相同的断言指纹**处失败 |
| `not_reproduced` | 目标执行了，但没有在原断言处失败（通过或在别处失败） |
| `target_not_run` | 进程正常结束但目标用例未执行 → **未判定** |
| `crashed` | 进程崩溃 / runner 异常 / 输出无法解析 → **未判定** |
| `timeout` | 进程超过单次超时被杀死 → **未判定** |

未判定结果不会被当成成功或失败用于删减，而是自动重试（最多基线 3 次、
删减/验证各 1 次重试）；预算耗尽仍未判定则任务标 `inconclusive` 或
`budget_exhausted`，并在页面说明。

## 目录结构

```
app/                Flask 应用、执行引擎、子进程 runner、SQLite 存储
  config.py         环境变量配置
  discovery.py      unittest 用例发现（dotted id）
  runner.py         子进程入口：按指定顺序跑一条序列，输出 JSON 报告
  engine.py         判定分类、最小化算法、逐项验证
  database.py       SQLite 任务/试跑记录持久化
  web.py            路由与后台 worker 线程
  templates/        页面（任务构建页、任务详情页）
samples/pollution/  可直接操作的顺序污染样例测试树
selftests/          本项目自身的 14 个自测
Dockerfile, docker-compose.yml, requirements.txt, wsgi.py
```

## 用 Docker Compose 启动（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

数据（SQLite 库、每次试跑的临时工作目录）保存在 compose 卷
`minimizer-data`（容器内 `/data`），重启不丢任务记录。

### 跟着样例点一遍（3 分钟）

样例测试树 `samples/pollution` 模拟典型的模块级共享状态污染：

- `test_04_bootstraps_environment` 把共享状态置为“已初始化”且不清理；
- `test_05_creates_account` 仅在“已初始化”时创建账户（也不清理）；
- 目标 `test_06_billing_report_has_no_account` 单跑通过，但在这两个前置
  之后于 `test_d_billing.py:18` 的 `assertEqual` 处失败；
- `test_01/02/03` 是无关噪音，用来演示自动删减。

操作步骤：

1. 打开首页，左侧“可用用例”里选中
   `tests.test_a_noise.TestNoise.test_01_sanity`、
   `...test_02_string_ops`、`...test_03_resets_own_state`、
   `tests.test_b_envsetup.TestEnvSetup.test_04_bootstraps_environment`、
   `tests.test_c_account.TestAccountCreation.test_05_creates_account`，
   点“加入前置”（或点“全部加入”），用上下移调整成 01→02→03→04→05。
2. 目标用例下拉选
   `tests.test_d_billing.TestBillingReport.test_06_billing_report_has_no_account`。
3. 试跑次数上限填 `40`，超时保持 `60`，提交。
4. 任务页自动刷新，完成后可看到：
   - 最短复现序列：`test_04... → test_05... → test_06...`（3 个，噪音被删）；
   - 逐项验证表：删除 `test_04` 或 `test_05` 后均 `not_reproduced`，
     两项都标“必要，保留”，任务状态 `reproduced`；
   - 试跑记录表：基线 1 次、删减 5 次、逐项验证 2 次，每行可查看完整输出。

想直接看未判定分类：把目标选为
`tests.test_z_undetermined.TestUndeterminedDemos.test_99_hard_crashes_process`
（崩溃 → `crashed`）或 `test_98_loops_forever`（超时 → `timeout`），
任务最终为 `inconclusive`，且全程不会被误判成复现。

## 排查自己项目的用例

方式一：挂载你的测试目录并覆盖环境变量。新建
`docker-compose.override.yml`：

```yaml
services:
  minimizer:
    environment:
      DDM_TEST_ROOT: /myproject/tests
      DDM_TEST_PATTERN: test_*.py
      DDM_RUN_TIMEOUT: "120"
    volumes:
      - minimizer-data:/data
      - /abs/path/to/your/project:/myproject:ro
```

然后 `docker compose up --build`。runner 会把 `DDM_TEST_ROOT` 加入
`sys.path`，用标准 unittest dotted id（`pkg.module.Class.method`）加载，
所以测试树需要是可导入的包结构（目录里有 `__init__.py`）。

支持的环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DDM_TEST_ROOT` | `samples/pollution` | 测试树根目录 |
| `DDM_TEST_PATTERN` | `test_*.py` | 发现用例的文件名模式 |
| `DDM_DB_PATH` | `data/minimizer.db` | SQLite 路径 |
| `DDM_DEFAULT_MAX_ATTEMPTS` | `30` | 表单默认试跑上限 |
| `DDM_RUN_TIMEOUT` | `60` | 单次试跑默认超时（秒） |
| `DDM_POLL_INTERVAL_MS` | `1500` | 任务页自动刷新间隔 |

方式二：不用 Docker（本机已有 Python 3.11+，并 `pip install -r
requirements.txt`）：

```bash
./run-local.sh            # flask 开发服务器
./run-local.sh gunicorn   # 或 gunicorn
```

## 运行本项目自测

```bash
python -m unittest discover -s selftests -t . -v
```

14 个自测覆盖：子进程 runner 的顺序保持/指纹/未知 id、五类判定分类
（含真实 SIGKILL 崩溃与真实超时）、端到端最小化与逐项验证、预算耗尽、
基线未复现短路、Flask 建任务与页面/输出接口。

## 设计边界（已知限制）

- 最小化以“断言指纹完全一致”（文件行号+异常类型+首行消息）判定复现；
  若被测代码行号频繁变动，可改用仅异常类型+消息（修改 `engine.py` 中
  指纹比较处）。
- 删减策略是保持顺序的单元素 delta-debugging，对前缀规模在几十个以内的
  场景足够；超大规模前缀可换 ddmin 分组策略。
- 单 gunicorn worker + 后台 worker 线程的设计同一时刻只串行处理一个任务；
  多任务在 SQLite 队列里排队，适合排查工具的吞吐场景。
- runner 用 `python -I` 隔离模式启动，不继承 `PYTHONPATH`；被测代码的
  导入路径只来自 `DDM_TEST_ROOT`，依赖需已安装在镜像/环境中。
