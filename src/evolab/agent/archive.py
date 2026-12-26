"""Only reconstruct stored observations. Replay never calls a model, Docker or a timer."""
import json
from pathlib import Path

from evolab.agent.branch import tree
from evolab.agent.search import reconstruct
from evolab.benchmarks.tasks import TASKS
from evolab.contracts import digest
from evolab.verification import RUN_ID


def render(record):
    config, result = record["config"], record["result"]
    task = result["manifest"]["task"]
    title = task if task == "D01" else f"{task} v{result['manifest']['version']} · {TASKS[task].entry}"
    live = config["origin"] == "provider"
    mode = "开发集 API 试跑" if live else "离线搜索"
    calls = sum(event["kind"] == "model" for event in record["events"])
    lines = [
        f"# EvoLab · {title} {mode}", "",
        f"运行 {config['id']} · {config['strategy']} · {config['model']} · {config['origin']}",
        f"开发集模型请求事件 {calls} 次。未进行正式实验或留出确认。" if live else
        "离线响应，未调用真实模型。仅为开发集演示，真实 Agent 效果及留出确认待验证。",
        "Token 以接口用量为准，异常时保留预扣。金额上界见试跑账本。" if live else
        "内置脚本以 UTF-8 字节模拟 Token，用量未知时保留预扣。无 API 支出。", "",
        f"状态 {result['status']} · {result['stop']} · 总耗时 {result['elapsed_ns']/1e9:.2f} 秒",
        "计时包含编解码与容器往返，不含判题。完整事件和源码见 [search.json](search.json)。", "",
    ]
    if "policy" in config:
        lines += [f"搜索策略版本 · {config['policy']}", ""]
    if record.get("schema")==5:
        lines.extend(["B/C 仅使用本路线的历史。D 每次只收到相同的公开根输入，先前结果仅供控制器去重。", ""])
    elif "memory" in config:
        lines.append("运行内经验 · " + ("开启" if config["memory"] else "关闭，仅归档"))
        lines.append("")
    for event in record["events"]:
        if event["kind"] == "timing" and event["value"][0].get("state") == "abandoned":
            lines.append(f"计时事件 {event['seq']} 的首次配对因进程中断作废，第二次从头测量。")
    if "control" in result:
        control = result["control"]
        s = control["summary"]
        lines.append(f"同版校准 · {s['decision']} · 样本前缀 {control['prefixes']}")
        if "calibration" in s:
            for name, stats in s["calibration"]["loads"].items():
                lines.append(f"- {name} 中位比 {stats['median']:.3f}×，相对四分位距 "
                             f"{stats['iqr']/stats['median']:.2%}")
        else:
            lines.append(s["reason"])
    for run in result["runs"]:
        u = run["used"]
        lines += ["", f"## {run['strategy']} · {run['decision']}", "",
                  f"请求 {u['requests']} 次，提案 {u['proposals']} 次，计入预算 {u['tokens']}，"
                  f"耗时 {run['elapsed_ns']/1e9:.2f} 秒。", ""]
        if "branch" in run:
            info = run["branch"]
            lines += ["实际分支 · " + ("是" if info["branched"] else "否"),
                      "从较早节点出发 · " + (", ".join(info["departures"]) or "无")]
            if "repair_attempts" in run:
                for item in run["repair_attempts"]:
                    lines.append(f"修复尝试 {item['parent']} → {item['child']} · {item['outcome']} · "
                                 f"通过门禁 {'是' if item['passed'] else '否'} · "
                                 f"获得合格加速 {'是' if item['accelerated'] else '否'}")
            else:
                lines.append("修复失败节点 · " + (", ".join(info["repairs"]) or "无"))
            lines += ["", "```text", *tree(run["nodes"]), "```", ""]
        for step in run["steps"]:
            action = step.get("action", {})
            lines.append(f"### 第 {step['turn']} 次 · {step['outcome']} · "
                         + ("继续" if step["continue"] else "停止"))
            if "retrieval" in step and step["retrieval"]["hits"]:
                trace = step["retrieval"]
                suggestion = trace["suggestion"]
                lines.append(f"经验命中 {', '.join(trace['hits'])} · 建议父节点 {suggestion['parent']} "
                             f"({suggestion['reason']})")
            if "branch" in run:
                ctx = step["request"]["context"]
                visible = "、".join(f"{p['id']} ({p['feedback']['status']})" for p in ctx["parents"])
                lines.append(f"第 {ctx['round']} 轮 · 位置 {ctx['slot']} · 可选 {visible} · 请求事件 {step['model_event']}")
                if "parent_reason" in action:
                    lines.append(f"选择 {action['parent_id']} · {action['parent_reason']}")
            if "policy" in config:
                choices = step["request"]["context"].get("parent_options", [])
                if choices:
                    lines.append("父节点依据 · " + "，".join(f"{p['id']} {p['reason']}" for p in choices))
                if "hint" in step["feedback"]:
                    lines.append("纠错建议 · " + step["feedback"]["hint"])
            if "node" in step:
                node = run["nodes"][int(step["node"][1:])]
                if "ast_like" in node:
                    lines.append(f"与 {node['ast_like']} 的 AST 相同，源码不同，仍独立核验。")
                if "experience" in run and "reused" in node:
                    lines.append(f"源码与 {node['reused']} 完全相同，复用结果并计入提案。")
                lines += [f"{node['parent_id']} → {node['id']} · {node['sha256'][:12]}",
                          action["hypothesis"], f"风险 · {action['risk']}"]
                gate = node.get("gate")
                if gate:
                    lines.append(f"门禁事件 {gate['event']} · {gate['status']}")
                example = node["feedback"].get("example")
                if example:
                    args = "，".join(f"{key}={example[key]}" for key in TASKS[task].args)
                    lines.append(f"公开反例 {example['id']} · {args}，期望 {example['expected']}，"
                                 f"实际 {example['actual']}，首错索引 {example['index']}。")
                if "timing" in node:
                    timing = node["timing"]
                    lines.append(f"计时事件 {timing['event']} · 样本前缀 {timing['prefixes']}")
                    final = timing["summary"].get("retest")
                    if final:
                        lo, hi = final["interval"]
                        lines.append(f"复测 G {final['G']:.3f}×，最差组 {final['worst']:.3f}×，"
                                     f"95% 分层重采样区间 [{lo:.3f}, {hi:.3f}]。")
                    else:
                        lines.append(timing["summary"]["reason"])
                else:
                    lines.append("该节点未发起计时。")
            elif action.get("action") == "finish":
                lines.append(f"建议选择 {action['node_id']} · {action['reason']}")
            lines.append("")
        lines.append(f"控制端选择 {run['selected'] or '未锁定'} · 停止原因 {run['stop']}")
    return "\n".join(lines) + "\n"


def save(record, root: Path):
    folder = root / record["config"]["id"]
    folder.mkdir(parents=True)
    (folder / "search.json").write_text(json.dumps(record, ensure_ascii=False, indent=2,
                                                   allow_nan=False), "utf8")
    (folder / "checksum.txt").write_text(digest(record) + "\n", "ascii")
    checked = replay(root, folder.name)
    (folder / "report.md").write_text(render(checked), encoding="utf8", newline="\n")
    return folder


def replay(root: Path, key):
    if key == "latest":
        key = max((d.name for d in root.iterdir() if d.is_dir() and RUN_ID.fullmatch(d.name)),
                  default="")
    if not RUN_ID.fullmatch(key):
        raise ValueError("missing search archive")
    folder = root / key
    try:
        raw = json.loads((folder / "search.json").read_text("utf8"))
        if digest(raw) != (folder / "checksum.txt").read_text("ascii").strip():
            raise ValueError("search checksum mismatch")
        if raw["config"]["id"] != key:
            raise ValueError("search identity mismatch")
        return reconstruct(raw)
    except (ArithmeticError, AttributeError, KeyError, IndexError, TypeError, SyntaxError) as exc:
        raise ValueError("invalid search evidence") from exc
