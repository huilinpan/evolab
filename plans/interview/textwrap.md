# 一个行尾空格如何改变回归结论

[CPython #139065](https://github.com/python/cpython/issues/139065) 描述了长单词前一个空格被误保留的问题。宽度为 12 时，首行的可见字符占 11 列，后面的空格刚好填满一行。旧版仍尝试切分下一个长单词，结果追加一个空片段。清理代码删除了这个空片段，留下它前面的空格。

[维护者修复](https://github.com/python/cpython/pull/139070)同时改了两个已有测试的期望。只运行修改前的测试，错误实现反而能全过。这里用同一套隔离配置交叉运行两个源码版本和两版完整的模块测试，最后才评价本地候选。

## 两份不同强度的证据

| 项目 | 官方 3.13 回移版，主证据 | 主线，补充兼容实验 |
|---|---|---|
| 原始来源 | [回移 PR #139903](https://github.com/python/cpython/pull/139903) | [PR #139070](https://github.com/python/cpython/pull/139070) |
| B0 父提交 | [b367d10](https://github.com/python/cpython/commit/b367d104edffa2523c0ee040f6ae7494b2dac9e9) | [5c942f1](https://github.com/python/cpython/commit/5c942f11cdf5f9d7313200983fa0c58b3bc670a2) |
| B1 修复提交 | [b1bc743](https://github.com/python/cpython/commit/b1bc743d3668847be3aca2ece1117082bbdd3753) | [1c598e0](https://github.com/python/cpython/commit/1c598e04361dbfc9cf465f3a02f83715c11b028c) |
| 上游测试 | 66 项完整模块测试 | 68 项完整模块测试 |
| 实际运行环境 | 锁定的 CPython 3.12.14 Linux 容器，原文件原样执行 | 同一镜像，加载实现时对两个正则表达式使用兼容映射 |
| 证据限制 | 仅验证此模块，未执行 CPython 全仓测试 | 不能据此声称在 3.14 或主线解释器原生通过 |

主线第一次在 3.12 加载时出现正则解析错误，尚未运行断言，单列为环境不兼容。根据 [Python 正则文档](https://docs.python.org/3.14/library/re.html#regular-expression-syntax)，3.14 的 `\z` 和兼容旧版本的 `\Z` 表示相同的字符串末尾。补充实验只在一次性容器内、固定主线实现导入期间转换这两处表达式，立即恢复原编译函数，再加载未改动的测试。回移版映射次数必须为零，主线必须为二，不能混用。

## 怎样读交叉表

T0 是 B0 随附的测试，T1 是 B1 随附的测试。重点看 `LongWordTestCase.test_break_long` 和 `LongWordTestCase.test_max_lines_long`。维护者在测试文件第 608、636 行修改首行期望。判定逐项比较整个列表，包含空白、标点、后续换行和截断占位符。

| 实现 | 观测首行，␠ 表示尾部空格 | 3.13 T0 | 3.13 T1 | 主线兼容 T0 | 主线兼容 T1 |
|---|---|---:|---:|---:|---:|
| B0 原版 | Did you say␠ | 66/66 | 64/66 | 68/68 | 66/68 |
| B1 维护者修复 | Did you say | 64/66 | 66/66 | 66/68 | 68/68 |
| L 本地修改 | Did you say | 64/66 | 66/66 | 66/68 | 68/68 |

每格在源码和隔离安装环境各跑两次。上表按单次列出。两项差异之外所有测试均通过。旧期望与修订语义冲突只作诊断，任何其他失败仍会阻止推荐。每个分支的原始版本、维护者版本和本地候选都有不同摘要。两条分支对应同一历史问题。

L 是 Codex 根据公开问题和已知测试期望在各自的 B0 上写的一行改动。把 `_wrap_chunks` 中删除尾部空白片段的单次判断改为循环，处理连续的空片段和空白片段。只允许这一处差异，通过完整字节摘要复核。作者已知答案，不能作为未见题或模型自主修复的依据。EvoLab 没有请求模型、回写原始项目或自动合并。

## 获取材料和离线运行

运行器不发起网络请求。当前材料存放在本机归档，未随仓库分发。独立复现可事先按下面的清单从 [CPython 官方仓库](https://github.com/python/cpython) 取得公开文件，保留许可、版本和版权信息。每个分支一个目录。静态读取只处理 JSON 和字节，不在宿主导入这些文件。

1. 从 GitHub API 的 `repos/python/cpython/git/commits/<B1完整提交>` 保存 `commit.json`。回移版另存 `repos/python/cpython/pulls/139903` 的 `backport-pr.json`。
2. 对父提交和修复提交分别用 `repos/python/cpython/contents/<路径>?ref=<完整提交>` 取三份文件。将原 JSON 按下表保存，另把 content 的 Base64 解码字节按原样写到同名去掉最后 `.json` 的文件，不转换换行。
3. [静态检查器](../../src/evolab/interview/textwrap_scope.py) 固定提交、父子关系、路径、文件摘要、测试变化和本地可改范围。目录中必须保留两版 LICENSE。

| 来源 | 父版本 | 修复版本 |
|---|---|---|
| Lib/textwrap.py | B0.py.json | B1.py.json |
| Lib/test/test_textwrap.py | T0.py.json | T1.py.json |
| LICENSE | LICENSE0.txt.json | LICENSE1.txt.json |

在项目 Python 环境中从源码仓库根目录执行。以下用回移版材料举例，新建输出目录。每一步保留打印的 SHA-256，在下一步传入对应摘要。不要从待验文件现算期望值。

```powershell
$case = 'evolab.interview.textwrap_case'
$src = 'runs/interview/B01/backport'
$run = 'runs/interview/example'
python -B -m $case scope --materials $src --out "$run/scope"
python -B -m $case controls "$run/scope" --materials $src --expect <清单摘要> --out "$run/controls"
python -B -m $case seal "$run/controls" --materials $src --expect <对照索引摘要> --out "$run/sealed"
python -B -m $case assess "$run/controls" --materials $src --expect <对照索引摘要> --candidate "$run/sealed" --candidate-expect <候选摘要> --out "$run/assessment"
python -B -m $case verify "$run/assessment" --materials $src --expect <三方索引摘要>
```

只有 controls 和 assess 会执行候选。前者每个分支启动 8 个测试容器，后者启动 4 个，另各有一个隔离探针。固定[容器程序](../../src/evolab/runner/worker_textwrap.txt)只接受同一分支的注册实现和测试组合，复核加载路径、代码摘要与导入绑定。原测试与候选同进程执行，显式读取断言的实际值和预期值并保存失败栈。它适用于本次已知内容的封闭对照，不接收任意第三方代码。

打开评估目录中的 report.md 查看结论。summary.json 提供逐次判定，controls.json 和 local.json 保存原始回执。离线 verify 需要原材料。另可用只依赖标准库的[独立核对脚本](accept_historical_case.py)直接复核同分支两份评估目录，不需要原材料或 Docker。

```powershell
python -I -B plans/interview/accept_historical_case.py <源码评估目录> <源码索引摘要> <安装包评估目录> <安装包索引摘要>
```
