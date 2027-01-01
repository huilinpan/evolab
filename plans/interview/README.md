# 在 Python 官方发布日志上复测两个历史函数

另一个独立案例见 [CPython 行尾空格缺陷三方对照](textwrap.md)。该案例使用维护者的修复前后测试和单独编写的本地候选。

[Python 3.12.0 更新日志](https://docs.python.org/release/3.12.0/whatsnew/changelog.html)的 Windows、macOS 和 Tools/Demos 三栏中，同一个维护任务会多次出现。我们想把这些任务按第一次出现的顺序列出来。若把去重后的列表排序，读者最先看到的任务就会改变。

[封存输入](cpython.json)只保留各条目开头的工单编号、栏目和位置。编号是字符串。答案由人工记录，控制端另按首次出现位置复核。样本事先公开，用于检验固定候选在外部数据上的行为。没有模型质量、速度或线上使用方面的结论。

| 窗口 | 原始编号 | 应保留的位置 | 可区分的行为 |
|---|---|---|---|
| W1 · 3.12.0 RC2 | 107565、106242、106844、107565、107565、95065 | 1、2、3、6 | 排序会改变首项，只合并相邻重复会留下第二个 107565 |
| W2 · 3.12.0 final | 109991、109991、109991 | 1 | 三种实现都会答对，用于说明单个样例的局限 |

## 复查与执行

在仓库根目录使用已安装的 Python 3.12.14 项目环境。命令使用全新输出目录，原有目录不会被覆盖。历史记录默认保存在本机的 `runs/` 下，未随仓库分发。已有冻结清单时，可以跳过前两步。只有完整实验目录时，可直接执行最后的离线复核。

1. `python -m evolab.interview sources --out runs/interview/demo/sources` 核对 roman 5.1、历史候选和库存反例。这里对 roman 检查文件及结果对象摘要。原实验工具的完整复核单独进行。
2. `python -m evolab.interview freeze --data plans/interview/cpython.json --out runs/interview/demo/frozen` 核对历史索引、源码、来源、类型和输入，冻结清单。检查清单并单独保留打印的 SHA-256。正式 A 批的清单摘要为 `ef5ab420594a6d6117409d237e755807e936f0c640927d077d64b022bd5e6606`。
3. `python -m evolab.interview run runs/interview/demo/frozen --expect <冻结清单摘要> --out runs/interview/demo/run` 使用本机 Docker 和项目锁定镜像。每格单独执行，容器只收到当前函数、类型执行所需参数与一个输入。完成后保留控制端打印的**索引摘要**，打开输出中的 `report.md`。
4. `python -m evolab.interview verify runs/interview/demo/run --expect <索引摘要>` 在断网环境核对文件、探针、源码、逐项输出、判决和展示表。无需 Docker、模型或旧归档。外部摘要必须来自独立保存的记录。

`controls_passed` 表示两种错误都在预定位置被抓到、两个窗口上 n1 均通过。旧 n0 来自回放，n1 来自测试替身的修复。第三份代码为人工对照。任一错误对照缺少预期差异，整组标为 `invalid_controls`。若对照有效但 n1 出错，则为 `candidate_rejected`。两者均保留报告并返回退出码 1。验证失败、探针异常或容器执行中断返回 2，执行中断保留已有回执和失败原因。

## 独立验收

独立安装本轮 wheel，核对实际导入路径，分别在源码和安装环境执行同一清单。用以下纯标准库脚本按预先写明的六格答案核对原始返回、判决、不同容器与清理记录。两份目录须来自不同的执行。脚本仅适用于上述冻结版本。

```powershell
python -I -B plans/interview/accept_external_cases.py --live <源码执行目录> --live-expect <源码索引摘要> --installed <安装包执行目录> --installed-expect <安装包索引摘要>
```

如果对方另给例子，先在本机独立 JSON 中写下输入与人工期望，例如 `{"words":["B","A","B"],"expected":["B","A"]}`。把第二步的 `--data ...` 换成 `--sample <文件>` 并更换所有输出目录。只运行 n1，不接受任意源码。该次记录单列为 `manual_sample`，不改变正式结果。勿输入私人或敏感数据，清单和回执会保存原始输入输出。
