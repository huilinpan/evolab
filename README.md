# EvoLab · Python 函数生成、优化与评测

**[打开新版交互演示](https://huilinpan.github.io/evolab/showcase.html)**　·　[下载单文件离线版](https://github.com/huilinpan/evolab/raw/refs/heads/main/docs/showcase.html)　·　[网站导览与构建](plans/showcase/README.md)

切换订单退款规则，观察生成代码与排名如何变化。再对照 CPython 的新旧断言，或检查为什么一个函数加速了 6.49 倍，整批查询反而更慢。网站使用已归档结果，无需登录、启动后端或配置模型。

[原版搜索画廊](https://huilinpan.github.io/evolab/)　·　[工程实现](#工程实现)　·　[验证报告](examples/20261218T140924673006Z-4cce17fb/report.md)

没有原函数时，可以从[中文需求生成代码](#从中文需求生成函数)，查看源码、测试和独立判定。有现成函数时，可以先[只读审查，再选择是否修复](#审查和修复已有函数)。原有优化入口用版本树记录改动，先在隔离环境里验证答案，再让候选与原版在相同输入上交替运行。

[![版本树搜索、AST 检查、Docker 沙箱和配对复测。点击打开 D03 文档词频案例。](docs/overview.png)](https://huilinpan.github.io/evolab/)

**21 条搜索轨迹 · 123 次历史模型请求**。轨迹来自历史开发集，在线演示直接回放已有记录，无需登录、安装 Docker 或调用模型。

**[用 Python 发布日志复测历史函数](plans/interview/README.md)**　同一串真实工单编号，排序去重和保留首次出现顺序有什么区别？可对照两个历史版本和一个人工错误样例，查看逐项输出与离线复核方法。

**[复现 CPython 换行缺陷](plans/interview/textwrap.md)**　为什么旧版通过全部旧测试却仍然有错？用维护者修订的断言对照原版、官方修复版和本地候选。

## 从中文需求生成函数

按[本地复查](#本地复查)安装项目。使用 Python 3.12.14 和本机 Linux Docker，按[容器测试说明](#可选的-docker-集成测试)准备锁定镜像。下面三条需求使用同一组公开订单，只改退款规则或人数。每条命令都要指定**全新目录**。

```powershell
python -m evolab doctor
python -m evolab generate --requirement "排除取消订单，按净消费额取前 2 名，同额按客户编号升序。" --out runs/gen-net
python -m evolab generate --requirement "排除取消订单，按实付总额排名，不扣退款，取前 2 名，同额按客户编号升序。" --out runs/gen-paid
python -m evolab generate --requirement "同额按客户编号升序，剔除已取消订单，扣除退款后按消费额取前4名。" --out runs/gen-four
python -m evolab generate --recheck runs/gen-net --out runs/recheck-net
```

打开各目录的 `report.md` 查看样本 A。客户 2 实付 600 分、退款 350 分，客户 3 实付 400 分。扣退款时客户 3 排第二，不扣时客户 2 排第二。

| 指标 | 人数 | 样本 A 返回值 |
| --- | ---: | --- |
| 净消费额 | 2 | `[1, 3]` |
| 实付总额 | 2 | `[1, 2]` |
| 净消费额 | 4 | `[1, 3, 2, 4]` |

### 先审阅需求，再生成函数

可选的 `plan` 入口将需求规划和编码分开。默认用现有规则，也可以指定一份与需求绑定的人工回放。以下例子展示固定词表以外的一种说法。先阅读原文、假设、签名、原文依据与公开示例，确认无误后再复制本版摘要。每次使用新目录。

```powershell
python -m evolab plan --requirement "设备报的是整数编号，每段连续相同的号只记头一个，隔开后再报还要记，保持原顺序。" --planner-replay plans/generation/planning/events.json --out runs/p31-plan
Get-Content -LiteralPath runs/p31-plan/plan.md -Encoding utf8
$approved = Read-Host "核对后粘贴本版 SHA-256"
python -m evolab plan --verify runs/p31-plan --expect $approved
python -m evolab generate --from-plan runs/p31-plan --confirm $approved --replay plans/generation/cycle.replay.json --auto-repair --out runs/p31-code
python -m evolab generate --recheck runs/p31-code --out runs/p31-recheck
```

`plan` 只写草案，不调用编码器或 Docker。成功时状态为 `awaiting_confirmation`，退出 0。缺条件、超范围、输入或来源异常时退出 2，查看 `plan.md` 的追问和建议。以下第一条故意缺少去重范围。

```powershell
python -m evolab plan --requirement "事件编号去重" --out runs/p31-ask
python -m evolab plan --revise runs/p31-ask --answer "相邻去重，非连续重复保留。" --out runs/p31-revised
```

修订保留原始需求、回答和前版摘要。可用的新版本会在旧目录新增 `superseded.json` 标记，保留原草案。旧版本、摘要错配或公开例子被改动时拒绝生成。新版本需要重新审阅，不能沿用旧摘要。`plan --verify` 只读复查当前可确认草案，不重新推理或执行候选。确认绑定的是用户手中保存的摘要，无法替代身份认证或验证文件来源。

- 在 `plan.json`、`calls.json` 查看草案和规划成本。编码前先冻结验收计划并写入 `plan_ref.json`，结果报告分别记录规划与编码来源。审核材料含需求原文，请保存在本地。
- 模型或回放调用记录包含会话、调用编号、父版本、输入和提示摘要。每次本地推理最多生成 2,048 个 Token，控制器拒绝超过 120 秒才返回的回复。该检查在返回时执行，无法强制中断卡住的本地运行时。没有采集的用量保持为空。
- 规划回放使用 `version=1`、`operation=plan`、`request_sha256`、`response`。请求摘要绑定原始输入、修订回答、前版摘要、能力清单和提示版本。可参考 [events.json](plans/generation/planning/events.json)。只改标点也可能导致 `replay_miss`，不会改用其他来源。
- 每次提交独立选择规划来源。未指定规划来源时使用规则。客户排行与整数相邻去重默认可用规则模板编码。已有 `generate --requirement`、`--spec`、`--recheck` 仍可单独使用。规划回放与候选回放不能混用。
- 仅在已有可信的本地运行环境并决定实际推理时，将上述两类任务的规划参数换为 `--planner-local-model <本地GGUF路径>`。编码模型另用 `--local-model`。目前只验收了规则、离线回放和模拟模型接口，**尚未验证真实模型的需求理解能力**。

### 从新签名生成 Python 纯函数（V3.2）

在 `plan --requirement` 中逐字使用下表的一句中文，先查看系统给出的签名、假设和样例。新增的三条规则按整句匹配，保留句末标点。其他行为可以提供结构化规格。三种任务共用一个隔离执行器，候选由显式指定的回放或本地编码模型提供。示例回放是人工编写的完整函数，运行示例无需接入模型。

| 中文需求 | 规格与候选回放 | 审阅重点 |
| --- | --- | --- |
| 按原顺序统计每段连续相同的整数，返回编号与次数。 | [runs](plans/generation/functions/runs.json) · [回放](plans/generation/functions/runs.replay.json) | 相同编号隔开后重新计数 |
| 按首次出现顺序对字符串去重。 | [unique](plans/generation/functions/unique.json) · [回放](plans/generation/functions/unique.replay.json) | 区分大小写，保留空格和 Unicode 原文 |
| 合并闭区间，按左端点升序返回。 | [intervals](plans/generation/functions/intervals.json) · [回放](plans/generation/functions/intervals.replay.json) | 允许反向端点，共享端点才算相接 |

```powershell
python -m evolab plan --requirement "按原顺序统计每段连续相同的整数，返回编号与次数。" --out runs/p32-review
Get-Content -LiteralPath runs/p32-review/plan.md -Encoding utf8
$approved = Read-Host "核对后粘贴本版 SHA-256"
python -m evolab plan --verify runs/p32-review --expect $approved
python -m evolab generate --from-plan runs/p32-review --confirm $approved --replay plans/generation/functions/runs.replay.json --out runs/p32-code
python -m evolab generate --recheck runs/p32-code --out runs/p32-retest
```

也可以用 `plan --function-spec plans/generation/functions/unique.json --out runs/p32-unique` 审阅规格，或直接对已经核对的规格执行以下命令。

```powershell
python -m evolab generate --spec plans/generation/functions/intervals.json --replay plans/generation/functions/intervals.replay.json --out runs/p32-intervals
```

自定义任务可将以下内容保存为 UTF-8 的 `lookup.json`。运行 `python -m evolab plan --function-spec lookup.json --out runs/lookup` 查看追问，再用 `python -m evolab plan --revise runs/lookup --answer "找不到键时返回空列表。" --out runs/lookup-v2` 逐项补充。

```json
{
  "version": "python-function-v1", "entry": "lookup",
  "parameters": [{"name": "items", "type": "dict[str,list[int]]"}, {"name": "key", "type": "str"}],
  "result": "list[int]", "requirement": "返回给定键对应的整数列表。",
  "assumptions": ["键区分大小写。"], "unresolved": ["找不到键时返回什么？"],
  "mutate_inputs": false,
  "examples": [{"inputs": {"items": {"a": [7, 2]}, "key": "a"}, "expected": [7, 2]}]
}
```

- 接受 1 至 8 个具名参数。类型支持有符号 64 位 `int`、`bool`、`str` 以及最多三层 `list[T]`、`dict[str,T]`。布尔值与整数分别检查。默认 `limits` 为每个容器 256 项、单个字符串 1,024 字节、每例输入及输出各 16,384 字节，可分别用 `max_items`、`max_string_bytes`、`max_bytes` 调低。只允许纯函数，禁止读写文件、联网、修改输入或提交可执行测试。
- 自备候选回放须含 `version=2`、`operation=generate`、`spec_sha256` 和仅含 `source` 的 `response`。规格摘要对补齐默认值后的 `plan.json` 中的 `spec` 做 SHA-256，使用按键排序、紧凑且保留中文的 UTF-8 JSON。也可从未提供编码来源时输出的 `function_manifest.json` 读取规格摘要。修改规格需重新绑定回放。未提供编码来源时不会自动套用源码模板。
- 先冻结期望，再做 AST 检查和 Docker 隔离验证。三个已登记行为各有 128 个独立样本。公开和独立测试都通过才返回 `verified`。仅有人工样例时最多为 `examples_passed`，无样例且无判据或仅有模型建议时为 `draft`，两者均退出 2。可在 `report.md` 查看公开反例和结论，独立样本不写入导出文件。可用 V3.4 的 `pipeline` 比较这三类任务的合格版本。
- 运行 `python plans/generation/accept_functions.py --out runs/p32-accept` 执行独立验收，另存最后打印的摘要。之后可用 `python plans/generation/accept_functions.py --verify runs/p32-accept --expect <已保存的摘要>` 离线复核归档。

### 审查和修复新签名（V3.3）

以下示例从一份空源码任务开始。人工回放故意让连续编号每次多计一次。控制器检查公开反例，在新的 Docker 容器中单独复现，再请求下一版。通过时 `solution.py` 为末版，`v0.py` 保留首稿。每次运行请用新目录。

```powershell
$spec = "plans/generation/functions/runs.json"
$demo = "plans/generation/general-demo"
python -m evolab generate --spec $spec --auto-repair --replay "$demo/cycle.json" --suggestions "$demo/suggestions.json" --out runs/p33-code
Get-Content runs/p33-code/report.md -Encoding utf8
python -m evolab review --spec $spec --source runs/p33-code/v0.py --out runs/p33-review
python -m evolab repair --spec $spec --source runs/p33-code/v0.py --replay "$demo/repair.json" --out runs/p33-repair
python -m evolab generate --recheck runs/p33-repair --out runs/p33-retest
```

- `review` 只读检查，示例对错误首稿预期退出 1。查看 `report.md` 中的实测差异及推测行号。修复不会写回 `--source`。查看 `changes.diff` 比较首末版本，各轮状态和父版本摘要在 `report.json` 中。仅 `verified` 表示通过该规格的独立测试。
- `--suggestions` 可选，格式见[模型建议输入](plans/generation/general-demo/suggestions.json)。只接受 1 至 16 个新输入，必须已有独立参考。控制器计算期望，拒绝携带答案的记录。人工样例、边界用例、变换样本和建议输入分别计数。冻结清单记录各层、测试和独立集摘要。重测自动沿用冻结输入。
- 仅对已复现的公开错误尝试修复，每轮重新运行所有公开用例。修复最多两轮，重复 AST、无进展、曾通过的用例失败、回放错配或独立验收失败都会停止。独立集不参与修复反馈。
- 单次生成可继续用 v2 回放。多步回放见 [cycle.json](plans/generation/general-demo/cycle.json)，版本 3 绑定 `spec_sha256`，按 `steps` 顺序读取。生成步骤使用 `operation=generate` 和空父摘要，修复使用 `operation=repair` 和当前源码原始 UTF-8 字节的 SHA-256。每步 `response` 只能含 `source`。更改输入文件的换行也会使父摘要失效。

### 复查独立评测集

[验收脚本](plans/generation/accept_general.py)冻结 30 个独立任务，覆盖数值聚合、序列变换、条件判断、文本和字符串列表五类行为。每个任务有一条同义需求，按同组计一次。三种开发任务的预置错误、正确对照和停止检查另列。每个评测任务的输入范围、边界、反转样本和参考判据见[参考定义](src/evolab/generation/general_profiles.py)。评测用结构化规格，中文改写只用于归组。以下命令需在仓库根目录的项目虚拟环境中串行运行。

```powershell
python plans/generation/accept_general.py --out runs/p33-eval
$saved = Read-Host "粘贴刚才另行保存的索引 SHA-256"
python plans/generation/accept_general.py --verify runs/p33-eval --expect $saved
```

查看 `summary.json` 中的 `development`、`evaluation.replay` 和 `evaluation.real`。首稿按启动任务数计算，生成修复按进入修复的任务数计算。回放预置三份错误首稿用于检查修复流程。真实推理暂无样本，分母为零不计算成功率。离线复核会重算文件索引、检查版本链、原始回执和汇总，无需再执行候选。

### 一次运行完成生成、修复和比较（V3.4）

下面用[人工回放](plans/generation/pipeline/unique.replay.json)演示。首稿错误地对字符串排序。审查会单独复现错误，修复后保留首个合格版。第二份样本仅改变注释，控制器跳过重复语法树。最后从合格版派生优化候选。使用全新目录，在项目虚拟环境中串行运行。

```powershell
$job = "runs/p34-unique"
python -m evolab pipeline --requirement "按首次出现顺序对字符串去重。" --replay plans/generation/pipeline/unique.replay.json --samples 2 --auto-repair --search 1 --optimize --budget 5 --out $job
Get-Content "$job/plan/plan.md" -Encoding utf8
$approved = Read-Host "核对需求、签名、假设和样例后输入本版 SHA-256"
python -m evolab pipeline --resume $job --confirm $approved
Get-Content "$job/report.md" -Encoding utf8
$saved = Read-Host "粘贴运行结束时另行保存的索引 SHA-256"
python -m evolab pipeline --verify $job --expect $saved
python -m evolab generate --recheck $job --out runs/p34-retest
```

也可以对已核对的规格直接运行 `python -m evolab pipeline --spec plans/generation/functions/unique.json --replay plans/generation/functions/unique.replay.json --out runs/p34-one`，或用 `--from-plan DIR --confirm SHA256` 引用既有纯函数草案。

- 默认只生成一份。可选 `--review` 复现公开错误，`--auto-repair` 允许最多两轮修复。`--samples 1..4` 控制独立首稿数量，`--search 0..8` 指定从父版本派生的次数。v4 回放按实际调用顺序列出 generate、repair 和 search，各步绑定规格与父源码摘要。旧版生成回放仍可读。显式本地模型需已有可信 GGUF，恢复时重新提供同一文件。本批只验收离线回放。
- `--optimize` 只对已登记负载的连续计数、字符串去重和闭区间合并生效。先用开发负载筛选，再独立验证选中的版本。最终比较在本地锁定 Docker 环境中进行，计时只覆盖函数调用。每档各 10 对同版校准和交替复测。校准中位数须在 0.90 至 1.10 之间，校准和复测的相对四分位距分别不超过 0.25 和 0.35。几何平均速度比至少 1.05，所有负载至少 0.95，95% 重采样区间下界大于 1 才推荐挑战者。未测、错误、噪声过高或收益不确定时保留原合格版。
- `--budget` 默认 16 次，规划登记、每次生成、修复、搜索和显式重试各占一份提案额度。实际模型请求和回放分列，未取得的 Token 用量留空。检查和计时单独记账，不消耗提案额度。`--pause-after N` 在下一次预留前暂停。使用 `pipeline --resume DIR` 继续，超时或中断需显式加 `--retry`，原预留仍计入。取消用 `pipeline --cancel DIR`，取消后不再派发，已运行的动作在检查点停止。不要同时启动其他计时或隔离任务。
- `baseline.py` 保留首个合格版，`solution.py` 为推荐版，`changes.diff` 比较两者。各版源码在 `versions/`，原始计时在 `report.json`。只有人工样例的任务不产生已验证交付。离线复核需要独立保存的 `index.json` 摘要。运行目录含原始需求、回放、源码与恢复数据库，请保存在本机。
- 运行 `python plans/generation/accept_pipeline.py --out runs/p34-accept` 做独立验收，再用 `python plans/generation/accept_pipeline.py --verify runs/p34-accept --expect <汇总摘要>` 复核。

### 按角色选择模型和回放来源（V5.0 · EV-P28）

在 `pipeline` 命令中使用 `--routes`，为每个启用的角色指定一种来源。未提供路由文件时，原来的单一回放或 GGUF 用法不变。此功能面向 CLI 的类型化纯函数流程。工作台继续使用原有离线来源。

**先跑离线示例**

[路由配置](plans/generation/routing/offline.json)使用规则解析中文需求，首次生成和搜索使用人工回放，修复通过进程内云端模拟器读取人工回复。无需密钥和模型下载，候选仍须在本机指定的禁网 Docker 镜像中运行。

```powershell
$job = "runs/routed-unique"
python -m evolab pipeline --requirement "按首次出现顺序对字符串去重。" --routes plans/generation/routing/offline.json --replay plans/generation/pipeline/unique.replay.json --samples 2 --auto-repair --search 1 --budget 5 --out $job
Get-Content "$job/plan/plan.md" -Encoding UTF8
$approved = Read-Host "核对需求后粘贴上方草案的 SHA-256"
python -m evolab pipeline --resume $job --confirm $approved
Get-Content "$job/report.md" -Encoding UTF8
$expected = Read-Host "粘贴运行结束时另行留存的索引 SHA-256"
python -m evolab pipeline --verify $job --expect $expected
```

**配置与限制**

- 版本号为整数 1。`plan` 明确指定规格来源。中文登记需求用 `rules`，审阅过的 `--spec` 用 `user_spec`，从已有草案确认时用 `confirmed_plan`。这三类规划均不触发推理。原先独立的 `plan` 命令仍有自己的规划协议。
- `roles` 必须列出 `generate`。启用 `--auto-repair` 时加上 `repair`，正数 `--search` 时加上 `search`。多余或缺少角色都会停止。每项需要 `kind`、逻辑模型名 `model` 和派发上限 `max_calls`（1～64）。独立判题、测试和验收始终由控制器负责。
- 共享 `--budget` 包含规划和每次实际派发的尝试，重试另占一次。路由中 `max_tokens` 限定单次输出（1～8192），`output_budget` 限定累计输出额度（1～524288），`timeout_seconds` 为单次响应时限（1～120）。按上限预留，收到合法输出用量后结算。未知用量保留整份预留，普通回放不占输出额度。额度不足的操作记为未启动。输入用量单列，额度不估算金额。
- 路由和回放在新建任务时冻结。恢复时不能覆盖配置。超时或中断需显式 `--retry` 且还有预算。超时后到达的结果不会进入版本树。套接字使用读写超时，另检查总耗时，无法保证服务端已停止计算。取消不会启动下一步骤。
- 报告逐角色区分实际请求、模拟请求、回放、失败和预留额度。模拟器若使用一条回放，会各计一次。复核使用外部留存摘要，重新核对公开输入、父版本、来源、回执和用量，不启动模型或 Docker。摘要不能认证作者。

| kind | 调用方式 |
| --- | --- |
| `replay` | 使用 `--replay` 指定的录制文件。按所有使用录制的角色的实际顺序消费，检查规格、操作与父版本。 |
| `cloud_mock` | 仅在内存中模拟请求和严格响应解析，与回放共用录制文件。必须显式设 `"fixture_credential": true`，它是测试开关。未提供真实云端传输，禁止在配置中填入密钥或服务网址。 |
| `local_model` | 使用 `--local-model` 指定本地 GGUF，恢复时重新提供同一文件并校验摘要。仅在本地推理环境已准备好时使用。 |
| `local_service` | 使用显式授权的本地聊天服务。角色配置填 `port`，启动和恢复命令均额外传相同的 `--local-port`。仅向 `127.0.0.1` 该端口发送一次 POST，不读取代理、不发现服务、不跟随跳转。 |
| `local_fixture` | 独立验收的回环测试替身。专用路径 `/fixture/chat`，响应需携带 `X-EvoLab-Fixture: 1`，单列为模拟。 |

本地服务须可信并由用户提前启动。配置片段可写为 `"generate": {"kind":"local_service","model":"my-coder","port":8172,"max_calls":1}`，所有本地服务角色共用同一批准端口（1024～65535）。服务应实现 `/v1/chat/completions` 的非流式子集，接受 JSON 消息、`max_tokens` 和 JSON 对象格式。成功响应需给出匹配的 `model`、唯一的 `choices` 项、正常停止原因 `stop` 和仅含 `role`、`content` 的助手消息。消息内容是只含 `source` 的 JSON 对象字符串。响应限 128 KiB。未启用认证头、工具调用或自动回退。请在使用前移除敏感内容，自动筛查无法识别所有隐私数据。

[独立验收脚本](plans/generation/accept_routing.py)只使用仓库样本、本机测试替身和禁网 Docker。用 `python plans/generation/accept_routing.py --out runs/check-routing` 创建记录。用 `python plans/generation/accept_routing.py --verify runs/check-routing --expect <另存的摘要>` 离线复核。模拟结果只用于验证工程流程，真实模型质量仍需独立验收。

### 本地代码工作台（V4.0）

使用已安装 Web 依赖的项目虚拟环境，运行以下两条命令之一。服务仅监听本机。默认只读，只在第二种启动方式下允许创建项目、修订规格、运行、取消和恢复任务。

```powershell
python -m evolab serve --runs-dir runs/web
python -m evolab serve --runs-dir runs/web --allow-run
```

打开 [代码工作台](http://127.0.0.1:8765/workspace)。原有[实验工作台](http://127.0.0.1:8765/)和历史画廊仍可使用。在同一目录同时只启动一个服务，选择专用本地目录，避免其他进程在运行期间改写内容。

1. 选择或新建项目，填写一条已登记的完整中文需求。试填“字符串去重”会要求补充顺序，修订后必须重新核对完整条件。未匹配的需求停在拒绝页，不派发代码。这里仅使用本地规则与随包提供的人工回放，不接入真实模型。
2. 核对 Python 签名、边界条件、公开样例及摘要，选择修复或规划后暂停。确认后走同一条 `pipeline`。连续计数的修复示例会重现首稿多计一次的错误。去重任务可以勾选配对实测，完整流程需要 5 份提案额度。各阶段使用同一份 SQLite 账本。暂停可跨服务重启恢复，中断后需显式同意重试，取消不再派发后续步骤。
3. 版本树支持 Tab 定位和空格选择。点击首稿看公开反例，点击子版本看父子差异。独立验证和配对实测分开标注。综合比值超过 1 仍需通过小输入保护、噪声和区间检查。预算区可展开每步结算和耗时。
4. 代码下载只提供已通过独立验证的建议版本。公开 HTML 报告包含版本关系、判定、测量和用量概览，不含项目名、需求、源码、样例、提示、路径或运行标识。原始报告、输入、工作目录和 SQLite 文件只供本机复查，请勿整体公开。

项目只接受服务生成的标识。运行目录为 `<runs-dir>/projects/<项目 ID>/<任务 ID>/run`，其中 `report.json` 的 `ledger.run_id` 与页面运行 ID 相同。单次任务可用 `python -m evolab pipeline --verify <运行目录> --expect <另存的 index.json 摘要>` 只读复核。已保存的本地摘要能发现意外更改，不能证明归档来源。

**浏览器独立验收**　需要 带内置 WebSocket 的 Node.js（本机验收使用 26.15）、本机 Edge 或 Chromium 和锁定的 Docker 镜像。以下脚本使用专用无头浏览器配置和本机临时端口，串行运行，每次使用全新目录。可通过 `--browser` 指定浏览器可执行文件。保管各命令输出的独立摘要，复核时不启动浏览器、不执行候选。

```powershell
python plans/generation/accept_workspace.py --out runs/web-check
python plans/generation/accept_result_views.py --out runs/views-check
python plans/generation/accept_workspace.py --verify runs/web-check --expect <工作台摘要>
python plans/generation/accept_result_views.py --verify runs/views-check --expect <结果视图摘要>
```

### 输入范围

支持客户消费排行和[相邻去重](#相邻去重和导入规格)。默认使用离线规则生成器 `rule_codegen`，无需模型、任务编号或原始代码。需求限 1–256 个字符，按去空白前的长度计算。订单短语可以调换顺序，中文标点、全角数字和空白均可识别。

| 必要条件 | 可用说法举例 |
| --- | --- |
| 取消单 | 排除取消订单、剔除已取消订单、忽略已取消的订单 |
| 金额口径 | 按净消费额、按净额、扣除退款后按消费额，或按实付总额、按支付总额、不扣退款 |
| 数量与顺序 | 取前 2 名、返回前 7 名。用 1–100 的十进制整数，前 K 名按金额降序 |
| 同额顺序 | 同额按客户编号升序、金额相同按客户 ID 从小到大 |

导出的 `rank_customers(orders, customers) -> list[int]` 只依赖内置功能。订单是三元组列表，每行依次为非负客户编号、整数分和状态。已付 `paid` 的金额非负，退款 `refund` 为负，取消 `cancelled` 整行排除。净额直接加带符号退款，实付只加已付金额。编号和金额都不接受布尔值。控制器在执行前校验测试输入。

只给查询列表中的客户排名，重复编号合并，无有效订单按零，零排在负净额前。最多返回 K 人，不足时返回全部，空查询返回空列表。两个输入列表都不能修改。

### 验收和重测

- 缺少条件或有冲突时返回 `needs_clarification`，非法长度或人数返回 `invalid_spec`，额外分组等不支持的要求返回 `unsupported`。这些路径只输出诊断，不启动容器。
- [控制器](src/evolab/generation/workflow.py)先冻结版本化规格和[独立用例](src/evolab/generation/acceptance.py)。订单判据逐客户扫描，[规则生成器](src/evolab/generation/codegen.py)只读规格，生成单遍聚合函数。通过 AST 检查后，Docker 只收到源码和输入。订单默认先验 6 个公开样本与 18 个变换用例，再用新容器验证 128 个固定种子的独立随机输入。保留集只报告汇总。
- `spec.json` 保存规格与来源，`solution.py` 保存候选，`tests.json` 保存公开输入和预期。`report.json` 和 `report.md` 给出判定、环境、源码摘要、公开反例和相对路径重测命令。原始需求、运行日志和保留集明细不写入报告。
- 使用 `--recheck` 时会根据规格重新计算公开答案、核对导出文件并重新验收。所有重测的源码均作为本地提交的 `local_candidate`，可通过 SHA-256 与首次生成记录核对。静态检查只接受单个指定函数和有限的内置调用。请勿在宿主机导入候选。
- **只有 `verified` 可交付**，退出码为 0。静态拒绝、错答、错误类型或修改输入返回 1。诊断、导出文件异常、环境或执行故障返回 2。Docker 不可用时保留未验证源码，状态为 `runner_unavailable`。超时、资源超限、协议异常与清理失败分别记录。生成入口只验证正确性，不参与版本树计时。

独立验收脚本 [accept.py](plans/generation/accept.py) 接受外部标注的 JSON 样本和 `--out` 新目录，通过命令行逐条核对 9 条需求、24 组公开结果、4 个错误实现、停用执行端和隔离重测。随仓库提供的 `tests/test_generation*.py` 可单独运行，无需外部样本。

### 相邻去重和导入规格

`collapse_runs(events) -> list[int]` 支持空列表、负数与非连续重复，不能改写输入。例如 `[4, 4, 1, 4, 4]` 得到 `[4, 1, 4]`。只说“事件编号去重”时会要求澄清。默认用 8 个公开样本验证保留段首和顺序，用 16 个变换样本检查成倍重复与幂等性，再隔离验证 128 个随机输入。控制器按连续段分组计算预期，候选使用独立实现。

```powershell
python -m evolab generate --requirement "事件编号相邻去重，非连续重复保留。" --out runs/events
python -m evolab generate --spec plans/generation/events.json --out runs/events-import
```

`--spec` 接受之前导出的 `spec.json`，也可自行编写 JSON。[事件示例](plans/generation/events.json)使用 `task` 和 `examples`，订单另需 `metric` 和 `k`。

```json
{
  "task": "rank_customers",
  "metric": "net",
  "k": 2,
  "examples": [
    {"orders": [[1, -10, "refund"]], "customers": [1, 2], "expected": [2, 1]}
  ]
}
```

最多追加 16 条公开示例，每个输入列表至多 256 项，整数绝对值不超过 `2**63 - 1`。控制器按任务契约独立复算每个 `expected`，冲突时拒绝。示例默认由用户核对。若只有模型自拟测试，请指定 `"example_origin": "model"`，本次只给出 `draft` 和验收缺口。文件使用 UTF-8。

### 审查和修复已有函数

以下示例把相邻去重误写成全局去重。第一条应拒绝这个函数，返回 1。公开反例 `[4, 1, 4]` 的正确结果为 `[4, 1, 4]`，错误实现返回 `[4, 1]`。第二条在新目录尝试局部修复，第三条独立复核修复后的文件。

```powershell
python -m evolab review --requirement "相邻去重" --source plans/generation/global_dedup.txt --out runs/review-global
python -m evolab repair --requirement "相邻去重" --source plans/generation/global_dedup.txt --out runs/fix-global
python -m evolab generate --recheck runs/fix-global --out runs/check-global
```

- `review` 只生成证据，不产生新代码。查看 `report.md` 中的实测差异、疑似位置和建议。位置是静态推测。只有删去任一输入项都不再失败时，才标记为逐项删除意义上的最小反例。
- `repair` 保留原文件，在新目录保存 `v0.py`、各轮候选、`solution.py`、报告和有改动时的 `changes.diff`。默认 `rule_repair` 只尝试几种局部修改，包括去掉退款的重复取绝对值、补全同额排序键和改正全局去重。没有匹配规则时返回 `no_patch`。
- 每轮重新检查签名、AST 和完整公开回归。最多修复两轮。重复语法树、失败集合不缩小、出现新回归或环境故障时停止。保留原反例和新增回归证据。只有开发集通过才进行一次独立验收。保留集失败立即停止，不将其内容交给修复器。

### 离线回放与可选本地推理

生成和修复都可额外指定 `--replay` 或 `--local-model`，两者互斥。示例回放文件是人工准备的候选，协议包含 `version`、`task`、`responses`，每条回复只允许 `source`。回放中不能更改期望、权限和预算。回放用完返回 `replay_miss`。

```powershell
python -m evolab generate --requirement "相邻去重" --replay plans/generation/collapse_runs.replay.json --out runs/replay-events
python -m evolab repair --requirement "相邻去重" --source plans/generation/global_dedup.txt --replay plans/generation/collapse_runs.replay.json --out runs/replay-fix
python plans/generation/accept_next.py --out runs/accept-next
```

本地推理适配器要求环境已安装 `llama-cpp-python`，使用 `--local-model <本地GGUF路径>` 明确指定可信模型文件。生成时只传受信规格、公开示例与格式，修复时只传契约、当前源码、公开失败与格式。响应必须是只含 `source` 的 JSON 对象。每次最多生成 2,048 个 token。缺文件或依赖时返回 `model_unavailable`，不会自动下载、切换来源或调用远程接口。报告分列请求、回放、模型文件摘要和可见用量，缺失用量保留为空。

本批仅验证了离线规则、回放和模拟模型接口。**真实 GGUF 生成和修复仍待复验**。客户排行和整数相邻去重可继续使用上述入口，新签名使用 V3.3 的 `--spec` 方式。

### 一次生成、审查和限轮修复

普通 `generate` 只验证首稿。加上 `--auto-repair` 后，从中文需求或 `--spec` 出发，用同一份测试计划验证首稿和最多两次修复。不需要提供原函数。这个选项和 `--recheck` 互斥。规格、回放和模型回复中的重复 JSON 字段都会被拒绝。

```powershell
python -m evolab generate --requirement "相邻去重" --auto-repair --replay plans/generation/cycle.replay.json --out runs/events-cycle
python -m evolab generate --recheck runs/events-cycle --out runs/events-retest
```

这个人工回放依次返回空列表、全局去重、相邻去重。前两版在开发集失败，第三版才进入独立验收。可在 `v0.py` 到 `v2.py`、`changes.diff` 和 `report.json` 核对每版源码、父版本摘要、失败用例、请求摘要与执行记录。只有 `deliverable=true` 的 `solution.py` 可以交付。拒绝时保留末稿供诊断。隔离环境不可用时停止，切勿在宿主机导入或运行这些文件。

### 固定双任务验收

每次使用新目录。以下命令依次执行，避免与计时、其他验收争用执行锁。

```powershell
python -m evolab generation-study --replay-dir plans/generation --out runs/generation-study
python -m evolab generation-study --verify runs/generation-study
python plans/generation/accept_cycle.py --out runs/accept-cycle
```

运行前将任务、预置源码、回放摘要及完整测试计划的摘要写入 `manifest.json`。两个任务族各从空源码生成一次。退款符号、同额排序、重复查询、全局去重这四个预置错误独立计算修复率，另用两份正确源码检查误拒。基础检查覆盖公开用例和变换用例，只有新增审查探针单独发现的错误才计入审查增量。每个样本从本任务族回放文件的第一条开始。回放内容为人工样例，仅用于验证流程。

`summary.md` 和 `summary.json` 分列首稿、生成后修复、最终通过、预置错误修复、审查增量和成本。无修复机会时分母为零，不报成功率。缺失的 Token 用量保留为空。来源或隔离环境不可用时单列阻塞和未启动项。命令退出码 0 表示本组通过，1 表示存在拒绝，2 表示被阻塞或输入无效。

独立保存首次运行打印的 `index.json` SHA-256。复核时追加 `--expect <外部保存的摘要>`，可发现整份记录被替换。仅使用 `--verify` 时检查内部一致性，退出码 0 表示记录通过复核，原实验仍可能失败或被阻塞。复核不加载模型、启动 Docker 或执行候选。外部摘要不能证明记录来源，完整复现实验需要原始回放或原模型和锁定镜像。

后续真实复验时在具备可信本地运行环境的机器上，将 `--replay-dir plans/generation` 换成 `--local-model <本地GGUF路径>`，单独指定新输出目录。一次加载模型，每个任务独立构造请求。对照结果只适用于这两类任务。

## 历史搜索早停策略回放

无需调用模型、无需安装 Docker，可对 `docs/index.html`（或独立 JSON 快照）中的历史轨迹做离线前缀回放，对比 5 种早停策略的请求数、Token 节省、最佳节点保持率与最大单路线相对 G 损失，并下钻查看版本树被截去的分支和 `D03-2C` 第 5 步关键回退案例。每次输出必须指定**全新目录**，不会改写 `docs/index.html`。

```powershell
python -m evolab stopping --snapshot docs/index.html --out runs/stopping-demo
python plans/stopping/accept.py docs/index.html plans/stopping/reference.csv --out runs/stopping-accept
```

导出目录包含 `summary.json`（结构化数据与来源摘要）、`routes.csv`（逐策略逐路线对照表）和 `report.html`（无外部依赖、可直接在浏览器离线打开的交互分析页）。当前公开画廊快照含 **27 个计划位置**（21 条已启动路线、6 个因同版噪声超限未启动位置，共 123 次请求、159,608 Tokens），6 个未启动位置单独展示，不计入已启动分母、不记为 0 分或失败：

| 策略 | 请求数 | Tokens | 相同最佳节点 | 最大单路线相对 G 损失 |
| --- | ---: | ---: | ---: | ---: |
| 完整历史 (`full`) | 123 | 159,608 | 21 / 21 | 0.00% |
| 最多 5 次 (`max_5`) | 103 | 129,954 | 19 / 21 | 2.76% |
| 最多 4 次 (`max_4`) | 83 | 100,766 | 15 / 21 | 18.72% |
| 连续 2 次未更新最佳 (`stale_2`) | 87 | 109,777 | 16 / 21 | 47.71% |
| 连续 3 次未更新最佳 (`stale_3`) | 109 | 139,395 | 19 / 21 | 18.72% |

回放严格仅依赖已出现的前缀决定停点，不读取未来步骤，也不代表重新调用模型后会得到相同节省。实现位于 [stopping.py](src/evolab/agent/stopping.py) 与离线模板 [stopping.html](src/evolab/web/static/stopping.html)。

## 失败归因与现任/挑战者独立配对复测

- **失败归因与可重放反例（EV-04）**：使用 `python -m evolab diagnose` 对历史搜索归档（`search.json`）或画廊快照做纯实测事实归因，严格区分 `wrong_answer`、`invalid_parent`、`duplicate`、`timeout` 等失败类别（不推测未证实根因，隐藏/随机用例自动脱敏）。公开失败会生成带独立判据校验和的反例 JSON，可通过 `--replay-counterexample` 在 Docker 内对同一反例隔离重放。
- **现任 vs 挑战者独立配对复测（EV-05）**：使用 `python -m evolab compare` 直接对两个通过正确性门禁的候选版本执行同机交替配对复测（偶对 `[incumbent, challenger]`、奇对 `[challenger, incumbent]`），先完成现任同版校准，再按预先锁定的实用差距门槛（默认 `G ≥ 1.05×`、`worst ≥ 0.95×`、95% 区间下界 `> 1.0×` 与噪声上限）给出 `challenger_wins`、`keep_incumbent` 或 `inconclusive` 裁决，并支持 `--replay` 离线核查配对顺序、统计与防篡改摘要。

```powershell
python -m evolab diagnose --snapshot docs/index.html --out runs/diag-gallery
python -m evolab diagnose --archive <search_run_dir> --out runs/diag-run
python -m evolab diagnose --replay-counterexample <ce.json> --source <candidate.py> --out runs/diag-replay
python -m evolab compare --task D01 --incumbent <inc.py> --challenger <chl.py> --out runs/h2h-live
python -m evolab compare --replay <h2h_dir> --out runs/h2h-verify
python plans/v11b/accept.py docs/index.html --out runs/v11b-accept
```

实现位于 [attribution.py](src/evolab/agent/attribution.py)、[judge.py](src/evolab/evaluator/judge.py)、[memory.py](src/evolab/agent/memory.py)、[paired.py](src/evolab/evaluator/paired.py) 与 [head_to_head.py](src/evolab/evaluator/head_to_head.py)。

## 导入本地 Python 项目与复现问题（V4.1）

从 EvoLab 根目录运行，使用本地 Python 3.12.14 环境。先准备干净快照，保持原目录静止，单独保存两条人工核对的输入与期望。项目代码和原测试只在锁定的禁网 Linux 容器内运行。导入与复核仅读取文件，不执行项目，不安装依赖，不需要模型。

下面使用[告警样例](plans/projects/alerts)。来源或事件码本身包含冒号时，两条不同的告警会生成同一个键。也可以换用[分箱样例](plans/projects/dispatch)，将入口改为 `freight.shipping:shipment`，验收文件换为 [dispatch.json](plans/projects/dispatch.json)。同一目的地的订单分开出现时会被多算一箱。这两个教学快照都没有专用适配器。

```powershell
$stage = "runs/import-alerts"
$run = "runs/baseline-alerts"
$cases = "plans/projects/alerts.json"
python -m evolab repo import plans/projects/alerts --entry alerts:active_alerts --out $stage
$inventory = (Get-FileHash "$stage/inventory.json").Hash.ToLowerInvariant()
python -m evolab repo check-import $stage --expect $inventory
python -m evolab repo baseline $stage --expect $inventory --cases $cases --out $run
$index = (Get-FileHash "$run/index.json").Hash.ToLowerInvariant()
python -m evolab repo check-baseline $stage --expect $inventory --cases $cases --run $run --run-expect $index
```

每次导入和运行都用新目录。核对命令首次输出的两个摘要并在目录外另存。后续复查使用留存值。导入清单给出文件摘要、实际导入的标准库、静态调用链、关联测试和受保护文件。源码副本设置为只读，运行前后校验。外部摘要可检测改动，不能证明文件作者或运行者身份。

### 适用范围与停止条件

- 支持平铺模块及带 `__init__.py` 的常规包，可将源码放在 `src/`。入口为模块顶层同步函数，使用位置参数。采用 `unittest.TestCase`，测试文件为 `test_*.py`、`*_test.py` 或置于 `tests/`，至少一个测试需关联入口。调用图覆盖直接调用、显式导入和别名，动态分派不在支持范围内。
- 仅接受 UTF-8 小型快照，合计不超过 512 KiB、100 个文件及目录项、10 层路径。使用英文字母、数字、下划线等简单文件名。除 Python 文件，仅支持根目录的 README.md、LICENSE、LICENSE.txt、仅含注释或空行的 requirements.txt 和仅声明简单项目元数据的 pyproject.toml。只开放[明确列出的标准库](src/evolab/project_scope.py)，不运行构建脚本。请先移除版本控制目录、环境目录、缓存和敏感材料。敏感文件名和常见凭证格式会触发拒绝，不能保证识别所有隐私数据。
- [独立验收文件](plans/projects/alerts.json)放在项目之外，包含 `control` 和 `issue`，各有位置参数数组 `args` 和 JSON 期望值 `expected`。两个输入必须不同。期望由控制端保留。测试、对照、问题初测、问题复测各自启动新容器，入口运行不携带原测试文件。
- 先通过全部原测试并核对成功用例 ID，再核对正常对照输出。两次问题运行必须稳定返回同一份错误输出，才报告 `reproduced`，退出 0。若问题输入已符合预期，返回 `not_reproduced`，退出 1。原测试失败、对照不符、输出不稳定、异常、超时、清理无法确认或证据不完整时停止，退出 2。复核命令退出 0 仅表示记录一致。
- 查看 `report.md` 的输入、期望、实际输出、耗时及验证计划。热点按最后一次问题运行中函数自身耗时排序，仅用于定位。候选范围不授予写回权限。V4.1 不生成多文件补丁，不发布原始报告。原始输入、响应、代码及测试资料保留在本机。

### 独立迁移验收

需要已有的 roman 5.1 固定源码包。使用下面的示例本地路径，脚本会检查原始包摘要。与其他隔离任务串行执行。测试材料包括两个新快照、原测试失败副本和缺依赖副本。固定 orders 与 roman 分列核对原测试、行为契约与工作负载。

```powershell
$roman = "runs/audit-v3/roman-5.1.tar.gz"
python plans/projects/accept_project_import.py --roman $roman --out runs/project-transfer
python plans/projects/accept_project_import.py --roman $roman --verify runs/project-transfer --expect <留存的汇总摘要>
```

## 多文件补丁、隔离复测和人工评审（V4.2）

在 V4.1 支持的小型 Python 项目上，先准备人工变更和独立验收。[库存样例](plans/multifile/stock)为查询列表中的 `null` 返回库存总数，保留普通查询的顺序、重复项和未命中结果。[变更清单](plans/multifile/stock.json)修改调用方和计数函数，新增汇总模块。[验收样例](plans/multifile/cases.json)由控制端保管。此流程不请求模型，也不写回原项目。

```powershell
$root = "runs/stock-review"
$stage = "$root/stage"
$patch = "$root/proposal"
$run = "$root/validation"
$cases = "plans/multifile/cases.json"
python -m evolab repo import plans/multifile/stock --entry catalog:inventory --out $stage
$inventory = (Get-FileHash "$stage/inventory.json").Hash.ToLowerInvariant()
python -m evolab repo propose-patch $stage --expect $inventory --edit catalog.py --edit tally.py --add summary.py --changes plans/multifile/stock.json --out $patch
$bundle = (Get-FileHash "$patch/bundle.json").Hash.ToLowerInvariant()
$approved = @($stage, "--expect", $inventory, "--patch", $patch, "--patch-expect", $bundle)
python -m evolab repo check-patch @approved
python -m evolab repo test-patch @approved --cases $cases --out $run
$index = (Get-FileHash "$run/index.json").Hash.ToLowerInvariant()
python -m evolab repo review-patch @approved --cases $cases --run $run --run-expect $index
```

逐步核对退出码。首次生成时将三个摘要与命令输出对照，在独立位置留存。复核旧结果时使用留存值。所有输出目录必须是新目录，位于输入和原项目之外。评审材料包含源码和测试数据，仅限本机。

- `--edit` 逐项批准入口可达的既有源码，`--add` 逐项批准同一源码目录中的新模块。清单以相对文件名为键。旧文件用一组不重叠、在原始字节中唯一命中的 `before` 和 `after` 文本，新文件用完整源码字符串。保持编码和换行一致。要求 2 至 12 个文件、至少一个旧文件，保留原函数签名，拒绝修改原测试、配置和未批准的路径。
- 原测试和正常对照先通过，旧版针对 `issue` 的两次隔离运行须给出一致的错误结果。候选须通过原测试、对照、新增验收及可选的 `extra` 数组（至多 12 条）。每条包含 `args`、`expected`。只向工作容器发送运行所需内容。缺少独立性能负载时，功能通过仅记 `functional_only`。
- 可为 `test-patch` 和 `review-patch` 同时加上相同的 `--loads FILE`。参见[独立验收脚本的 workload 函数](plans/multifile/accept_multifile.py)。`target` 是两版均可达的辅助函数，`loads` 包含函数 `function`、业务入口 `report`、保护负载 `sparse_queries` 和 `repeated_queries`，分别给出独立的位置参数与期望。两轮各 40 对，先同版校准再交替复测。耗时包含通信及数据复制。噪声、置信区间、函数与入口加速、保护负载和综合比值共同决定建议。未测量峰值内存。
- `test-patch` 对保留原版、拒绝和证据不足返回 2。若已生成完整索引，仍可查看失败原因。`review-patch` 从原始回执重算并核对交付文件，不启动容器，返回 0 仅表示记录一致。摘要不能认证作者。所有建议都需要人工决定。

直接查看 `$run/report.html`，或安装本地 Web 组件后运行以下命令，打开[只读评审页](http://127.0.0.1:8765/patch-review)。

```powershell
python -m evolab serve --patch-review $run --review-expect $index
```

默认只交付 `bundle.json`、`forward.diff` 和 `reverse.diff` 三份补丁文件。若从页面下载，请放入同一个全新目录，以该目录替换 `$approved` 中的补丁路径，仍使用原批准摘要和导入快照。确认范围和风险后，可在另一终端使用上述变量演练应用和回滚。两条命令均创建新目录，输入文件或目录内容漂移会停止。

```powershell
python -m evolab repo apply-copy @approved --input plans/multifile/stock --out "$root/applied"
python -m evolab repo undo-copy @approved --input "$root/applied" --out "$root/restored"
```

完整演练需串行运行 `python plans/multifile/accept_multifile.py --out runs/multi-check`，再使用其输出的摘要运行 `python plans/multifile/accept_patch_review.py --source runs/multi-check --source-expect <摘要> --out runs/review-check`。前者需要本地锁定的 Docker 镜像，后者需要 Web 组件、支持内置 WebSocket 的 Node.js 和 Edge 或指定的 Chromium（`--browser`）。两者均可把 `--out` 改成 `--verify` 并加上各自的 `--expect <摘要>` 只读复核。

## 生成函数性能优化与仓库范围/热点计划

- **首个合格生成函数接入性能评测（EV-G06）**：使用 `python -m evolab optimize` 冻结经 `generate`/`repair` 导出的规格与首个合格版，构造任务族专用负载（订单排行覆盖 `small_guard`、`high_cancel`、`high_refund`、`many_customers`；相邻去重覆盖 `small_guard`、`long_runs`、`alternating`、`mixed_runs`），在隔离容器内对新旧实现执行同一独立规格复核、同版噪声校准与交替配对复测。报告分列生成/修复成本、正确性复核与函数配对耗时；错答、噪声超限或 `small_guard` 退化均保留首个合格版。支持 `--challenger`、`--replay-candidate`、`--rule-optimize` 与只读防篡改回放 `--replay-archive`。
- **仓库入口调用链与影响范围（EV-06）**：使用 `python -m evolab repo scope <snapshot>` 纯静态解析入口调用图与可达调用链（不导入、不执行快照代码），在 `plans/repo-sample`（orders）上从 `report_workload.py:render_report` 定位到准入目标 `inventory_counts.py:count_orders`，并识别不适合自动修改的函数（如 `append_log` 的文件 I/O、签名缺失、外部状态与入口不可达）。
- **仓库热点诊断与优化计划（EV-07）**：使用 `python -m evolab repo plan <snapshot>` 结合范围分析与隔离诊断采样（`timing_phase=diagnostic_only`，与正式配对计时严格分离，`formal_timing_executed=False`、`auto_apply=False`），输出按累计耗时排序的热点表、调用次数、峰值内存、绑定代表性与保护负载及逐项准入/排除理由，并支持 `--profile-evidence`、`--live`（容器隔离采集）与 `--verify` 防篡改复核。

```powershell
python -m evolab optimize --from <verified_gen_dir> --rule-optimize --out runs/gen-opt
python -m evolab optimize --from <verified_gen_dir> --challenger <cand.py> --out runs/gen-opt-cand
python -m evolab optimize --replay-archive <opt_dir> --out runs/gen-opt-verify
python -m evolab repo scope plans/repo-sample --out runs/orders-scope
python -m evolab repo plan plans/repo-sample --profile-evidence <profile.json> --out runs/orders-plan
python -m evolab repo plan plans/repo-sample --live --out runs/orders-plan-live
python -m evolab repo plan plans/repo-sample --verify runs/orders-plan
python plans/evg06_v12/accept.py runs/evg06-ev07-accept
```

实现位于 [optimize.py](src/evolab/generation/optimize.py)、[session.py](src/evolab/runner/session.py)、[repository.py](src/evolab/repository.py) 与 [repo_profile.py](src/evolab/repo_profile.py)。

## V2.0 受限仓库补丁、隔离复验与入口评审报告

- **受限仓库补丁（EV-08）**：使用 `python -m evolab repo patch <snapshot> --plan <plan_dir>` 绑定 EV-07 准入目标，在内存中构建单函数最小 diff（支持 `--rule`、`--candidate` 与离线 `--replay`，拒绝伪造来源与越界修改原测试/入口/配置文件），证明原快照未改动且可字节级回滚，支持 `--verify` 防篡改校验。
- **仓库测试与隔离复验（EV-09）**：使用 `python -m evolab repo verify <snapshot> --patch <patch_dir>` 在只读禁网的独立容器内按序执行原版测试、原版差分、候选差分（含输入原地修改监测）、候选全量测试与入口复核；全零输出、漏重复查询、原地改入参及越界变更均被明确拒绝，Docker 不可用时立即停止返回 `inconclusive / runner_unavailable`，绝不退回宿主机执行。
- **入口级性能评审报告（EV-10）**：使用 `python -m evolab repo entry-review <snapshot> --patch <patch_dir> --verify-dir <verify_dir>` 汇总隔离复验、入口主路径（`function`、`report`）与保护负载（`sparse_queries`、`repeated_queries`）交替配对证据、内存峰值与最小 diff；仅当入口主路径、函数直测、综合几何均值与全部保护负载均达标时给出 `recommend_review`（不自动写回），单函数加速但入口无稳定改善（`entry_speedup_insufficient`）或保护负载退化（`guard_regression`）均保留原版。导出 `review.json`、`checksum.txt`、`patch.diff`、`report.md` 与无外部依赖防 XSS 的离线 `report.html`，支持 `--replay` 全链路防篡改复查。

```powershell
python -m evolab repo plan plans/repo-sample --live --out runs/v20-plan
python -m evolab repo patch plans/repo-sample --plan runs/v20-plan --rule --out runs/v20-patch
python -m evolab repo patch plans/repo-sample --verify runs/v20-patch
python -m evolab repo verify plans/repo-sample --patch runs/v20-patch --out runs/v20-verify
python -m evolab repo entry-review plans/repo-sample --patch runs/v20-patch --verify-dir runs/v20-verify --live --out runs/v20-review
python -m evolab repo entry-review plans/repo-sample --replay runs/v20-review
python plans/v20_repo/accept.py runs/v20-accept
```

入口评审的 `--live` 会重新验证补丁，在独立容器中采集入口 Python 分配峰值，再按同版校准、交替复测顺序计时。计时归档包含预热、重复次数、输出摘要与清理凭据。用 `--timing-evidence` 导入的样本会标为 `imported`，仅供复算。旧版未保存完整凭据的归档需重新采集。校验和可以核对内容一致性，无法证明文件来自可信机器。

实现位于 [repo_patch.py](src/evolab/repo_patch.py)、[repo_verify.py](src/evolab/repo_verify.py) 与 [repo_review.py](src/evolab/repo_review.py)。

## 固定仓库新增小功能与 Critic 增量检错实验（EV-G07 / EV-11 / EV-12）

- **固定仓库新增功能（EV-G07）**：使用 `python -m evolab repo feature plans/repo-sample` 先核查 `orders` 真实字段（仅含商品编号 `items: list[int]`，不伪造退款或状态口径），在受限副本新增纯函数 `inventory_counts.py:top_ordered_items(items: list[int], k: int) -> list[int]`。先验证旧版通过原测试且新功能失败（先红后绿），再复核旧行为回归、52 组公开/属性/保留集新功能用例与改动范围（禁止改原测试与既有 `count_orders`/`append_log`），交付最小 diff、回滚校验与 `--verify` 复验命令。
- **冻结独立错误候选集（EV-11）**：`python -m evolab critic catalog` 导出覆盖 `D01`、`D02`、`D03` 的 18 条冻结候选（12 条错误候选含 6 条基础样例覆盖 + 6 条逃逸基础样例的真实隐蔽缺陷如零值真值、重复订单元组去重、换行分词、float64 64 位精度损失及 `casefold` 连字遗漏 + 6 条正确对照候选），逐条记录错误机制、受影响行为、参考实现、基础覆盖标记与独立判据见证输入。
- **属性测试与 Critic 增量检错实验（EV-12）**：`python -m evolab critic experiment` 在等量用例预算（每任务 12 条属性用例 vs 12 条 Critic 探针，Critic 仅生成受限输入、真值全由控制器独立判据计算）下比较基础测试、属性测试与 Critic 增量检出、正确候选误拒数、失败重现率、测试有效率及 `6 次提案` vs `5 次提案 + 1 次复核` 固定预算情景推算。两组沿用同一候选集，没有真实派发不同数量的提案。没有新增检出或发生误拒时输出**负结论**，支持 `--live`（Docker 隔离）、`--observations` 与 `--replay` 防篡改校验。

```powershell
python -m evolab repo feature plans/repo-sample --rule --out runs/feat-orders
python -m evolab repo feature plans/repo-sample --verify runs/feat-orders
python -m evolab critic catalog --out runs/ev11-catalog.json
python -m evolab critic experiment --live --out runs/ev12-live
python -m evolab critic experiment --observations <obs.json> --out runs/ev12-obs
python -m evolab critic experiment --replay runs/ev12-obs --out runs/ev12-verify
python plans/evg07_v21/accept.py runs/evg07-v21-accept
```

实现位于 [repo_feature.py](src/evolab/repo_feature.py)、[buggy_set.py](src/evolab/benchmarks/buggy_set.py) 与 [critic_study.py](src/evolab/agent/critic_study.py)。

## 跨任务经验卡、多角色对照与 CI 回归门禁（EV-13 / EV-14 / EV-15）

EV-13 和 EV-14 采用固定的合成样本。可复核卡片过滤、预算记账、回包合并与汇总方式，表中的合格率和单位成本不能用于声称真实模型收益。普通 CI 默认只对照 Roman 契约样例。提供 `--roman-archive` 后先校验发布包摘要，再检查其真实源码。独占环境门禁依赖采集方如实声明环境。

- **跨任务经验卡与无记忆对照（EV-13）**：`python -m evolab memory-exp --out <dir>` 仅允许来自训练集的跨任务经验卡进入上下文，按任务与任务族双重防泄漏（拒绝同题、同族与非训练集卡片），严格保留既有 `memory.MAX_BYTES = 2048` 字节上限与整包 token 上界；对照 `no_memory`、`route_memory_only` 与 `cross_task_cards`，诚实披露经验误导导致的退化案例并支持 `--replay` 防篡改校验。
- **单角色、同提示并行与角色分工对照（EV-14）**：`python -m evolab multiagent --out <dir>` 在每题共享 6 次请求预算下对照 `single_role`、`same_prompt_parallel` 与 `role_split` 三组架构；强制先预留再派发（预算零超发，不确定用量不退还）、按稳定规范序合并并行回包（打乱到达顺序树哈希完全不变）、迟到回包不产生新节点、复测排他串行，并记录未启动单元、首轮通过率、修复率、误拒数、重复源码与单位成本。
- **两阶段 CI 回归与第二项目复核（EV-15）**：普通共享 CI（`.github/workflows/evolab-ci.yml` 与 `python -m evolab ci-gate check`）只验 `orders` 与第二个固定项目 `roman-5.1` 的正确性契约、独立罗马数字判据（0–4999）、规则补丁 AST 及报告校验和（`formal_timing_executed=False`）；独占主机性能门禁（`python -m evolab ci-gate perf-check`）拒绝共享 CI 证据，在校准或复测噪声超限时返回 `inconclusive_noise`（绝不触发错误退化报警），仅在稳定退化时返回 `regression_confirmed` 并保留首次可疑变更与对照基线。

```powershell
python -m evolab memory-exp --out runs/ev13-memory
python -m evolab multiagent --out runs/ev14-multiagent
python -m evolab ci-gate check --orders plans/repo-sample --out runs/ev15-ci-check --check-report runs/ev13-memory --check-report runs/ev14-multiagent
python -m evolab ci-gate perf-check --evidence <perf_evidence.json> --out runs/ev15-perf
python plans/ev13_15/accept.py runs/ev13-15-accept
```

实现位于 [experience.py](src/evolab/agent/experience.py)、[multiagent.py](src/evolab/agent/multiagent.py)、[ci_gate.py](src/evolab/ci_gate.py) 与 [evolab-ci.yml](.github/workflows/evolab-ci.yml)。

## 受限调度策略实验（EV-16）

```powershell
python -m evolab policy-study --snapshot docs/index.html --out runs/policies
python -m evolab policy-study --snapshot docs/index.html --replay runs/policies
python plans/ev16/accept.py runs/ev16-accept
```

[实验代码](src/evolab/agent/policy_study.py)只在已登记的早停策略之间选择。输入为既有历史，未发起模型请求，也不改动搜索、验证器或执行权限。每条路线最多 6 步，四组共用相同路线与顺序。每组在 D01 提案三次，保留起始配置作为可选项，先比较丢失最佳节点的路线数、最大 G 损失，再比较请求和 Token 数。D02、D03 只参与选型。

| 对照组 | 下一代如何产生 |
| --- | --- |
| 起始配置 | 每次均使用完整历史 |
| 固定外循环 | 依次测试最多 5 次、最多 4 次、连续 3 次未更新 |
| 反馈继承 | 首轮最多 5 次，后代读取父代训练结果，按退化情况放宽或收紧限制 |
| 断开继承 | 每代从初始配置重新提案，父代结果不进入提案函数 |

`study.json` 保存配置、父代、实际读取的结果摘要和逐路线失败数据。`report.md` 汇总退化和回滚。当前公开样本中，三个提前停止方案均丢失了验证路线的最佳节点，保留 `full`。21 条路线来自 3 个题目，不能用作独立封存任务。

若新数据通过验证选型，可在创建实验时用 `--seal-sha256` 预先绑定未公开输入文件的原始字节摘要，再执行下面的单次确认。

```powershell
python -m evolab policy-study --snapshot <开发快照> --confirm <已冻结目录> --sealed <封存输入.json>
```

封存输入仅含 `schema`（`evolab-sealed-routes-v1`）、`origin`（`external_trace` 或 `synthetic_fixture`）、`task`（登记且与开发集不同族的任务）和 `runs`（沿用历史步骤格式，路线编号形如 `H01-1B`）。拒绝未承诺、同族、重复、无数据以及超预算输入。开封前先独占创建 `opened.json`，同一目录内不能重试。确认只比较冻结方案与完整历史，出现退化或无收益即回滚。成功也只建议人工复核。重放会检查原始输入、决策和输出，无法替代外部保管、来源审计或跨目录防重放。封存副本只保留在本地实验目录。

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

请串行执行非容器回归、Docker 回归和各批独立验收。它们共用仓库计时锁，并发启动可能使环境检查失败。每次验收使用新的输出目录。真实模型生成、修复和多角色实验需要单独准备本地权重，离线样本不能代替实测。

## 数据与范围

公开版保留离线搜索、评测、任务恢复和回放，移除了在线模型调用与计费入口。交互页展示历史开发集结果，仓库级验证使用固定规则补丁，恢复演练使用合成数据。它们分别说明系统行为，不代表生产环境收益或完整的策略对比实验。

演示中的第三方材料说明见 [版权声明](docs/COPYRIGHT.txt) 和 [许可文本](docs/LICENSE.txt)。
