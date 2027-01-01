"""Server-owned workspace paths and immutable, rule-based plan revisions."""
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from fastapi import HTTPException

from evolab.contracts import digest
from evolab.evidence import read_json
from evolab.generation import function_spec, pipeline_archive, plan_files

ID = re.compile(r"[a-f0-9]{32}")
PROFILES = {"runs-v1":"runs", "unique-strings-v1":"unique", "closed-intervals-v1":"intervals"}
QUESTIONS = {
    "字符串去重":("重复项按什么顺序保留？请提供完整需求。","unique-strings-v1"),
    "合并区间":("端点是否闭合？按什么顺序返回？","closed-intervals-v1"),
    "连续计数":("如何区分相邻段并返回计数？","runs-v1"),
}


def checked(path, *, tree=False):
    if path.is_symlink() or path.is_junction():
        raise ValueError("linked artifact")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError("reparse point")
    if stat.S_ISDIR(info.st_mode):
        if tree:
            for child in path.iterdir():
                checked(child, tree=True)
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("unsafe artifact")
    return path


def folder(parent, name):
    if not ID.fullmatch(name):
        raise HTTPException(404, "项目或任务不存在")
    path = checked(parent/name)
    if not path.is_dir():
        raise HTTPException(404, "项目或任务不存在")
    return path


def save(path, data):
    checked(path)
    tmp = path.with_name(".write-"+uuid4().hex)
    with tmp.open("xb") as f:
        f.write(pipeline_archive.encode(data))
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def draft(text):
    spec = function_spec.registered(text)
    if spec:
        plan = function_spec.draft(spec, origin="rules")
        return dict(status=plan["status"], origin="rules", digest=plan["plan_sha256"],
                    signature=spec.signature, kind=PROFILES[spec.reference], examples=plan["examples"][:2],
                    assumptions=plan["assumptions"]), plan
    common = dict(origin="rules", digest=digest(dict(requirement=text)))
    if text in QUESTIONS:
        question, ref = QUESTIONS[text]
        return dict(common, status="needs_clarification", question=question,
                    suggestion=function_spec.PROFILES[ref][2]), None
    return dict(common, status="unsupported",
                reason="暂未匹配已登记的纯函数。离线工作台支持三条完整需求，不执行文件、网络或系统操作。"), None


def revision(path, project, text, prev=None):
    if prev and (prev["status"] not in ("needs_clarification","unsupported") or prev["revision"] >= 16):
        raise HTTPException(409, "请新建任务")
    history = prev["history"]+[{
        k:prev[k] for k in ("revision","requirement","status","digest","question","reason") if k in prev
    }] if prev else []
    info, plan = draft(text)
    if plan:
        for name, data in (("plan.json",pipeline_archive.encode(plan)),
                           ("calls.json",pipeline_archive.encode(plan["planning"])),
                           ("plan.md",plan_files._markdown(plan))):
            pipeline_archive.publish(path, "plan/"+name, data)
    task = dict(info, id=path.name, project=project, requirement=text,
                history=history, revision=len(history)+1)
    save(path/"task.json",task)
    return task


class Workspace:
    def __init__(self, service):
        self.service = service

    @property
    def root(self):
        return checked(checked(self.service.root)/"projects")

    def project(self, key):
        path = folder(self.root,key)
        meta = read_json(checked(path/"project.json"))
        if meta["id"] != key:
            raise ValueError("moved project")
        return path, dict(id=key,name=meta["name"])

    def task(self, project, key, *, inspect=True):
        path = folder(self.project(project)[0], key)
        info = read_json(checked(path/"task.json"))
        if info["id"] != key or info["project"] != project:
            raise ValueError("moved task")
        if info["status"] == "running" and self.service.active != key:
            info["status"] = "interrupted"
        if inspect:
            # The worker atomically renames temporary files during publication.
            # A live poll only consumes metadata and the immutable preview.
            checked(path/"plan", tree=True)
            checked(path/"run", tree=info["status"]!="running")
            fields, plan = draft(info["requirement"])
            if info["digest"] != fields["digest"] or info.get("kind") != fields.get("kind"):
                raise ValueError("changed specification")
            if plan:
                plan_files.confirmed(path/"plan",info["digest"])
                for field in ("signature","assumptions","examples"):
                    if info[field] != fields[field]:
                        raise ValueError("changed preview")
        return path, info

    def listing(self):
        def keys(path):
            children = (checked(p) for p in path.iterdir() if ID.fullmatch(p.name))
            return [p.name for p in sorted(children, key=lambda p:p.stat().st_mtime_ns, reverse=True)] if path.is_dir() else []
        projects = []
        for key in keys(self.root):
            path, info = self.project(key)
            tasks = []
            for item in keys(path):
                _, data = self.task(key,item,inspect=False)
                tasks.append({k:data[k] for k in ("id","requirement","status","revision")})
            projects.append(dict(info,tasks=tasks))
        return dict(projects=projects, allow_run=self.service.enabled, active=self.service.active)
