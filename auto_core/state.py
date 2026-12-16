# -*- coding: utf-8 -*-
"""当日状态持久化：解决「断点续跑」和「不知道哪些做过」。

按日期保存，跨天自动重置。文件在 _auto/state/<adapter>.json。
"""
import json, os, time

from . import device

STATE_DIR = os.path.join(device.ROOT, "_auto", "state")
os.makedirs(STATE_DIR, exist_ok=True)


class State:
    """单个 App 的当日任务状态。"""

    def __init__(self, name, max_fail=2):
        self.name = name
        self.max_fail = max_fail
        self.path = os.path.join(STATE_DIR, name + ".json")
        self.today = time.strftime("%Y-%m-%d")
        self.data = self._load()

    def _load(self):
        if os.path.exists(self.path):
            try:
                with open(self.path, encoding="utf-8") as f:
                    d = json.load(f)
                if d.get("date") == self.today:
                    return d
            except Exception:
                pass
        return {"date": self.today, "tasks": {}}

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def rec(self, name):
        return self.data["tasks"].setdefault(
            name, {"done": 0, "fail": 0, "last": "", "ts": ""})

    def is_pending(self, task):
        """这个任务还值得尝试吗？"""
        r = self.rec(task.name)
        if r["done"] >= task.max_times:
            return False
        if r["fail"] >= self.max_fail:
            return False
        return True

    def mark_done(self, name):
        r = self.rec(name)
        r["done"] += 1
        r["fail"] = 0
        r["last"] = "done"
        r["ts"] = time.strftime("%H:%M:%S")
        self.save()

    def mark_fail(self, name, reason=""):
        r = self.rec(name)
        r["fail"] += 1
        r["last"] = ("fail: " + reason)[:80]
        r["ts"] = time.strftime("%H:%M:%S")
        self.save()

    def summary(self, tasks):
        """返回简短状态摘要。"""
        parts = []
        for t in tasks:
            r = self.rec(t.name)
            parts.append("%s %d/%d%s" % (
                t.name, r["done"], t.max_times,
                "" if r["fail"] == 0 else " 失败%d" % r["fail"]))
        return " | ".join(parts)
