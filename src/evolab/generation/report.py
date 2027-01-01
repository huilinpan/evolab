"""Portable evidence. The public JSON files never include a holdout row."""
import json
from pathlib import Path

from evolab.generation.acceptance import AcceptancePlan

REASONS = {
    "model_unavailable": "找不到可用的本地 GGUF 文件或 llama-cpp-python 运行时，真实推理待复验。",
    "model_error": "本地模型未完成推理，未改用其他生成来源。",
    "invalid_response": "提案必须是仅含 source 的 JSON 对象，并符合源码长度限制。",
    "replay_miss": "回放不存在、与当前任务不符或没有下一条候选。",
    "duplicate": "重复的源码或语法树，未再次执行。",
    "no_progress": "公开失败集合未缩小，停止修复。",
    "regression": "新版本未通过此前已通过的用例，停止修复。",
    "budget_exhausted": "已用完两轮修复预算。",
    "no_patch": "现有规则无法针对这个反例提出局部修改。",
    "holdout_failed": "独立验收失败，停止反馈和修复。",
    "already_correct": "原函数已通过，无需修改。",
    "verified": "公开、变换和独立随机用例均通过，容器清理已确认。",
    "invalid_source": "静态检查未通过，候选未执行。",
    "runner_unavailable": "隔离执行环境不可用。请检查 python -m evolab doctor 和执行锁。",
    "cleanup_failed": "无法确认容器已清理。请检查本地 Docker 环境。",
    "wrong_answer": "返回的编号、顺序或结果长度与独立判据不符。",
    "invalid_type": "必须返回整数列表，布尔值无效。",
    "input_mutated": "调用改变了订单或查询列表。",
    "protocol_error": "返回数据不完整、格式异常或超出协议限制。",
    "runtime_error": "隔离执行时出现异常。",
    "syntax_error": "容器内编译失败。",
    "timeout": "隔离执行超过时限。",
    "memory_limit": "超过容器内存限制。",
    "output_limit": "超过日志输出限制。",
}


def public_tests(plan: AcceptancePlan):
    return [dict(id=c.id, **c.inputs.model_dump(mode="json"), expected=list(c.expected))
            for c in plan.public]


def write_json(path: Path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                    encoding="utf-8", newline="\n")


def _markdown(report):
    status = report["status"]
    label = {"generate": "生成与验证", "review": "只读审查", "repair": "限轮修复"}
    title = label.get(report.get("command"), "需求诊断")
    verdict = "可交付" if report["deliverable"] else "**不可交付**"
    if report.get("command") == "review":
        verdict = "仅出具审查证据，未改写源码。"
    lines = [f"# EvoLab · {title} · {status}", "", verdict, ""]
    if ref := report.get("plan_ref"):
        planning = ref["planning"]
        lines.extend([f"[已确认草案](plan_ref.json) · 第 {ref['revision']} 版 · `{ref['plan_sha256']}`",
                      f"规划来源 `{planning['origin']}` · 请求 {planning['requests']} 次"
                      f" · 回放 {planning['replays']} 条", ""])
    if provider := report.get("provider"):
        lines.extend([f"来源 `{provider['origin']}` · 本地推理请求 {provider['requests']} 次"
                      f" · 离线回放 {provider['replays']} 条", ""])
    if "questions" in report:
        lines.extend(f"- {question}" for question in report["questions"])
        return lines
    info, env, check = report["candidate"], report["environment"], report["static"]
    description = (f"{report['metric']} · 前 {report['k']} 名" if "metric" in report
                   else "保留每段连续重复事件的第一个编号")
    lines.extend([
        report["reason"], "",
        f"- 规格 `{report['version']}` · {description}",
        f"- 来源 `{info['origin']}` · 源码 SHA-256 `{info['sha256']}`",
        f"- AST 检查 {'通过' if check['passed'] else check['reason']}",
        f"- Python {env['python']} · Docker {env.get('server', env['status'])} · `{env['image']}`",
        f"- 每个容器限 {env['wall_seconds']} 秒、{env['memory_mib']} MiB、1 CPU。仅验证正确性。",
        "", "| 验收集 | 通过 / 计划 | 状态 |", "| --- | --- | --- |",
    ])
    for key, name in [("public_summary", "公开"), ("properties", "变换与探针"), ("holdout", "独立随机")]:
        group = report[key]
        lines.append(f"| {name} | {group['passed']} / {group['total']} | {group['status']} |")
    lines.extend(["", "| 样本 | 预期 | 实际 | 状态 |", "| --- | --- | --- | --- |"])
    for row in report["public"]:
        lines.append(f"| {row['id']} | {row.get('expected', '—')} | {row.get('actual', '—')} | {row['status']} |")
    if attempts := report.get("attempts"):
        stop = report["stop"]
        if report.get("auto_repair"):
            lines.extend(["", f"首稿 `{attempts[0]['status']}` · 已验证修复 {report['repair_rounds']} 轮",
                          "[查看首稿](v0.py)"])
        lines.extend(["", "## 审查记录", "", f"停止原因 `{stop}` · {REASONS[stop]}", ""])
        for attempt in attempts:
            lines.extend([f"### {attempt['id']} · {attempt['status']}", "",
                          f"来源 `{attempt['origin']}` · SHA-256 `{attempt['sha256']}`", ""])
            for finding in attempt["findings"]:
                if finding["basis"] == "observed":
                    scope = "逐项删除均无法复现" if finding["minimal"] else "未证明最小"
                    lines.extend([f"实测 `{finding['impact']}`，下列输入{scope}。",
                                  f"建议检查第 {finding['line']} 行，位置由静态规则推测。", "",
                                  "```json", json.dumps(finding["example"], ensure_ascii=False), "```"])
                else:
                    lines.append("静态拒绝，未执行。")
                lines.extend([finding["suggestion"], ""])
        if report["regressions"]:
            lines.extend(["新增回归用例 " + "、".join(report["regressions"]), "",
                          "```json", json.dumps(report["regression_example"]), "```"])
        if report["repair_rounds"]:
            lines.append("[查看原稿与末稿差异](changes.diff)")
    if example := report.get("counterexample"):
        lines.extend(["", "## 公开反例", "", "```json", json.dumps(example, ensure_ascii=False), "```"])
    elif report["holdout"]["status"] not in {"not_started", "passed"}:
        lines.extend(["", "独立验收未通过，保留集输入和答案不导出。"])
    if "recheck" not in report:
        lines.extend(["", "[规格](spec.json) · [公开测试](tests.json) · [判定记录](report.json)"])
        return lines
    lines.extend(["", "## 隔离重测", "", "在此目录中使用已安装 EvoLab 的 Python 3.12.14 环境。每次使用新输出目录。",
                  "", "```sh", report["recheck"], "```",
                  "", "[规格](spec.json) · [候选](solution.py) · [公开测试](tests.json) · [判定记录](report.json)"])
    return lines


def save_report(out, report):
    if report["status"] in REASONS:
        report["reason"] = REASONS[report["status"]]
    write_json(out / "report.json", report)
    (out / "report.md").write_text("\n".join(_markdown(report)) + "\n", encoding="utf-8", newline="\n")
