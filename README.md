# EvoLab · Python 代码优化与评测 Agent

**[▶ 在线回放](https://huilinpan.github.io/evolab/)**　·　[下载离线版](https://github.com/huilinpan/evolab/raw/refs/heads/main/docs/index.html)　·　[工程实现](#工程实现)　·　[验证报告](examples/20261218T140924673006Z-4cce17fb/report.md)

优化一个 Python 函数时，Agent 发出六次请求，为什么保留第五次提出的版本？EvoLab 用版本树记录每次改动，先在隔离环境里验证答案，再让候选与原版在相同输入上交替运行。

[![版本树搜索、AST 检查、Docker 沙箱和配对复测。点击打开 D03 文档词频案例。](docs/overview.png)](https://huilinpan.github.io/evolab/)

**21 条搜索轨迹 · 123 次模型请求 · 1,051 项本地测试通过**。轨迹来自历史开发集，在线演示直接回放已有记录，无需登录、安装 Docker 或调用模型。

## 2 分钟演示

| 时间 | 操作 | 看什么 |
| --- | --- | --- |
| 0:00–0:30 | 打开[演示](https://huilinpan.github.io/evolab/)，点「播放案例」 | 文档词频任务共发出 6 次请求。观察当前保留版本何时改变。 |
| 0:30–1:00 | 点第 5 次请求，或搜索 `D03 #84` | 从 n1 分出 n4。对照代码差异，查看 4 组负载上的复测结果。 |
| 1:00–1:30 | 切换「错答」和「复用」 | 查看哪条输入暴露了错误，以及相同源码为何不再计时。 |
| 1:30–2:00 | 在「预算对照」里将上限从 6 调至 5 | 回放的请求总数从 123 降到 103。21 条轨迹中，19 条仍选中同一版本。 |

[![第 5 次请求的版本树、代码差异与复测结果](docs/replay.png)](https://huilinpan.github.io/evolab/)

## 从一次回退看分支搜索

在演示中搜索 `D03 #84`。文档词频任务要求同一个词在每篇文档中只计一次。直接省掉去重会改变答案，重复词就是能识别这类错误的反例。

第 2 组的分支搜索先保留了 n1。沿其他路径尝试后，第 5 次请求回到 n1，从这里生成 n4。它只对目标词做去重，通过复测，在四种负载上相对原始基线的**几何平均加速比为 6.67×**。第 6 次请求没有超过它，最终保留 n4。

这个数字只对应开发集中的这一条轨迹。切换到「错答」「复用」或「噪声停止」，可以查看系统在什么情况下拒绝给出新的性能成绩。

## 工程实现

| 需要解决的问题 | 实现方式 | 源码 |
| --- | --- | --- |
| 连续修改容易丢掉先前的好版本 | 记录父子关系、可选父节点和当前最佳版本，允许从旧节点重新分支。复用已评测的相同源码，避免重复计时。 | [版本树](src/evolab/agent/branch.py) · [搜索](src/evolab/agent/search.py) |
| 候选可能答错、超时或修改输入 | 在禁网、只读、非特权的 Linux 容器中执行，限制 CPU、内存和进程数。先检查答案和执行行为，通过后才允许计时。 | [Docker Runner](src/evolab/runner/docker.py) · [判定](src/evolab/evaluator/judge.py) |
| 单次耗时容易受机器波动影响 | D01 用相同源码校准噪声，再按负载配对测量基线和候选。初筛后独立复测，结合几何平均和最差负载判断是否保留。 | [配对测量](src/evolab/evaluator/paired.py) · [调度](src/evolab/agent/scheduler.py) |
| 任务中断后难以确认哪些结果有效 | 用 SQLite 记录运行状态和事件。恢复前检查已有记录，保留可审查的搜索轨迹。 | [存储](src/evolab/agent/storage.py) · [恢复](src/evolab/agent/recovery.py) |

## 本地复查

使用 Python 3.12，在仓库根目录创建并激活虚拟环境后运行以下命令。

```sh
python -m pip install -e ".[web,test]"
python -m evolab report --runs-dir examples
python -m evolab repo inspect plans/repo-sample
python -m pytest -q -m "not docker"
```

- **验证报告**会校验随仓库提供的 D01 历史记录。15 个手写候选在 133 组输入上得到预期分类，其中 5 个可进入计时，包含基线和重复对照。该样例只验证正确性与执行边界。
- **仓库检查**会读取示例项目并列出可评测对象。可对照 [示例项目](plans/repo-sample) 查看输入和约束。

### 可选的 Docker 集成测试

使用控制端 Python 3.12.14、本地 Linux Docker 引擎和[指定摘要的镜像](src/evolab/runner/image.txt)。以下为 PowerShell 命令。镜像已在本地时可跳过第一行。确认 `doctor` 返回 `ready` 后再运行测试。

```powershell
docker pull (Get-Content src/evolab/runner/image.txt)
python -m evolab doctor
$env:EVOLAB_DOCKER_TESTS = "1"
python -m pytest -q -m docker
```

在 Bash 中可用 `export EVOLAB_DOCKER_TESTS=1` 启用容器测试。未设置该变量时，pytest 会跳过这组测试。环境不满足时，执行器不会改在宿主机运行候选。

本地验证通过 **1,011 项非容器测试**和 **40 项 Docker 集成测试**。后者覆盖手写候选的正确性、超时与输出限制、隔离环境和容器清理等行为。

## 数据与范围

公开版保留离线搜索、评测、任务恢复和回放，移除了在线模型调用与计费入口。交互页展示历史开发集结果，仓库级验证使用固定规则补丁，恢复演练使用合成数据。它们分别说明系统行为，不代表生产环境收益或完整的策略对比实验。

演示中的第三方材料说明见 [版权声明](docs/COPYRIGHT.txt) 和 [许可文本](docs/LICENSE.txt)。
