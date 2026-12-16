# -*- coding: utf-8 -*-
"""调度循环：扫描任务 → 执行 → 验证 → 记录。"""
import time

from . import actions, device, screen, tasks as taskmod
from .state import State


class Runner:
    def __init__(self, adapter, only=None, log_fn=print):

        self.adapter = adapter
        self.only = only
        self.log = log_fn
        self.state = State(adapter.name)
        self._last_scroll_sig = None

    # ---------------------------------------------------------- 弹窗
    def handle_dialogs(self, max_rounds=12, steps=None):
        """按适配器优先级处理弹窗链。

        adapter.dialog_steps = [(名字, 关键词, 最多点几次, 点后等待秒), ...]
        顺序即优先级。比如网易云：
            先领奖励（立即领取）→ 再继续观看 / 看广告额外领 → 跳落地页 → 关闭
        返回 True 表示至少处理过一个弹窗。
        """
        steps = steps or getattr(self.adapter, "dialog_steps", None)
        if not steps:
            # 兜底：用旧的关键词列表
            steps = [("dialog", tuple(self.adapter.dialogs), max_rounds, 2)]

        handled = False
        counts = {}
        for _ in range(max_rounds):
            lines = screen.see(fresh=True)
            picked = None
            for name, kws, limit, wait in steps:
                if counts.get(name, 0) >= limit:
                    continue
                for ln in lines:
                    n = ln.get("n", "")
                    if not n or len(n) > 18:
                        continue
                    if any(k in n for k in kws):
                        picked = (name, ln, wait)
                        break
                if picked:
                    break
            if not picked:
                break

            name, ln, wait = picked
            counts[name] = counts.get(name, 0) + 1
            self.log("    弹窗[%s]：点「%s」@(%d,%d)" %
                     (name, ln["n"][:14], ln["x"], ln["y"]))
            device.tap(ln["x"], ln["y"])
            time.sleep(wait)
            handled = True

            # 跳到第三方 App / 落地页 → 等够时间（10~15s）再回来
            if name in ("jump_app", "open_ad", "learn_more"):
                time.sleep(12)
                for _ in range(6):
                    if device.foreground_pkg() == self.adapter.pkg:
                        break
                    device.back()
                    time.sleep(2)
                # 第三方 App 拦截返回键（如京东首页）→ HOME + 重开
                if device.foreground_pkg() != self.adapter.pkg:
                    device.home()
                    time.sleep(1)
                    device.launch(self.adapter.pkg)
                    time.sleep(4)
                # 可能还停在广告页，再处理一轮
                time.sleep(1)
        return handled

    # ---------------------------------------------------------- 页面判断
    def is_home(self, lines=None):
        lines = lines if lines is not None else screen.see(fresh=True)
        return self.adapter.is_home(lines)

    def ensure_home(self, max_back=6):
        """回到任务页。先把弹窗处理掉，再必要时返回。"""
        for _ in range(2):
            self.handle_dialogs(max_rounds=14)
            lines = screen.see(fresh=True)
            if self.adapter.is_home(lines):
                return True
            pkg = device.foreground_pkg()
            if pkg != self.adapter.pkg or not self.adapter.is_home_window():
                device.back()
            else:
                device.back()
            time.sleep(2)
        # 还没回去就再试几次
        for _ in range(max_back):
            lines = screen.see(fresh=True)
            if self.adapter.is_home(lines):
                return True
            device.back()
            time.sleep(2)
        if device.foreground_pkg() != self.adapter.pkg:
            device.launch(self.adapter.pkg)
            time.sleep(3)
        return self.adapter.is_home(screen.see(fresh=True))

    # ---------------------------------------------------------- 滚动
    def scroll_to_top(self, times=8):
        for _ in range(times):
            device.swipe(540, 700, 540, 2000, 220)
            time.sleep(0.25)
        time.sleep(0.8)

    def scroll_down(self):
        """下滚一屏；如果内容没变（到底了）返回 False。"""
        before = self._fingerprint(screen.see(fresh=True))
        device.swipe(540, 1800, 540, 700, 350)
        time.sleep(1.2)
        after_lines = screen.see(fresh=True)
        after = self._fingerprint(after_lines)
        return after != before

    @staticmethod
    def _fingerprint(lines):
        return "|".join(sorted(ln.get("n", "") for ln in lines if ln.get("n")))[:400]

    # ---------------------------------------------------------- 执行
    def _resolve(self, task):
        a = task.action
        if a == "browse":
            return actions.act_browse
        if a == "open_app":
            return actions.act_open_app
        if a == "listen":
            return actions.act_listen
        if a == "video":
            return actions.act_video
        if a.startswith("custom:"):
            return self.adapter.custom_actions.get(a.split(":", 1)[1])
        return None

    def _btn_text(self, btn):
        if btn.get("line"):
            return btn["line"].get("n", "")
        return ""

    def execute(self, task, btn, lines_before):
        self.log("")
        self.log("任务: [%s]" % task.name)
        self.log("  按钮 %s @(%d,%d)%s" % (
            self._btn_text(btn) or "(推定)", btn["x"], btn["y"],
            " [推定坐标]" if btn.get("inferred") else ""))
        before = self.adapter.read_balance(lines_before)
        btn_before = self._btn_text(btn)

        fn = self._resolve(task)
        if fn is None:
            self.log("  ✗ 没有实现动作 %s" % task.action)
            self.state.mark_fail(task.name, "no action")
            return False

        try:
            ok_flow = fn(self, task, btn)
        except Exception as e:
            self.log("  ✗ 执行出错: %s" % e)
            self.state.mark_fail(task.name, "error")
            return False

        if not ok_flow:
            self.log("  ✗ 流程没走通（未能回到任务页）")
            self.state.mark_fail(task.name, "not home")
            return False

        # 验证：回顶部看余额 + 按钮状态
        # 验证前先把弹窗处理干净（奖励弹窗会遮挡任务列表）
        self.handle_dialogs(max_rounds=8)
        lines_after = screen.see(fresh=True)
        after = self.adapter.read_balance(lines_after)
        title2, btn2 = taskmod.locate(
            lines_after, task, self.adapter.default_buttons, self.adapter.button_x)
        btn_after = ""
        if title2 is not None:
            btn_after = taskmod.row_button_text(lines_after, title2)
        elif btn2 is not None:
            btn_after = self._btn_text(btn2)

        success = False
        reason = ""
        # 奖励弹窗也是成功证据（「恭喜您获得XXX云贝」）
        popup = any("恭喜您获得" in ln.get("n", "") or
                    ("已获得" in ln.get("n", "") and "云贝" in ln.get("n", ""))
                    for ln in screen.see(fresh=False))

        if before is not None and after is not None and after > before:
            success = True
            reason = "云贝 %d→%d" % (before, after)
        elif popup:
            success = True
            reason = "出现奖励弹窗"
        elif title2 is None and not task.extra.get("strict"):
            success = True
            reason = "任务行已消失"
        elif title2 is None and task.extra.get("strict"):
            success = False
            reason = "任务行消失但余额未增加（strict）"
        elif btn_after and any(k in btn_after for k in
                                ("已完成", "已领取", "已预约", "已签到", "已分享")):
            success = True
            reason = "按钮变为「%s」" % btn_after
        elif btn_after and btn_after != btn_before:
            success = True
            reason = "按钮「%s」→「%s」" % (btn_before, btn_after)
        elif task.extra.get("multi"):
            success = False
            reason = "按钮未变，余额未读到/未增加"

        if success:
            self.log("  ✓ 成功（%s）" % reason)
            self.state.mark_done(task.name)
        else:
            self.log("  ✗ 未确认成功（按钮仍为「%s」，余额 %s→%s）" %
                     (btn_after or "?", before, after))
            self.state.mark_fail(task.name, "not verified")
        return success

    def run(self, max_steps=60):
        self.log("=== %s 开始 ===" % self.adapter.label)
        if not self.ensure_home():
            self.log("不在任务页，请先手动打开云贝中心后重试")
            return
        self.scroll_to_top()

        steps = 0
        blocked = set()          # 本轮已命中但无法执行的任务名
        while steps < max_steps:
            steps += 1
            lines = screen.see(fresh=True)
            pending = [t for t in self.adapter.tasks
                       if (not self.only or t.name in self.only)
                       and self.state.is_pending(t)
                       and t.name not in blocked]

            executed = False
            for t in pending:
                title, btn = taskmod.locate(
                    lines, t, self.adapter.default_buttons, self.adapter.button_x)
                if not title:
                    continue
                if btn.get("inferred") and t.extra.get("no_infer"):
                    self.log("跳过[%s]：没识别到按钮文字，换屏找" % t.name)
                    blocked.add(t.name)
                    continue
                self.execute(t, btn, lines)
                executed = True
                blocked.clear()
                break

            if executed:
                continue

            # 本屏没有可做的了 → 下滚
            if not self.scroll_down():
                if blocked:
                    self.log("已到底。无法执行的任务: %s" % ", ".join(sorted(blocked)))
                else:
                    self.log("已到底，没有更多可做任务")
                break

        self.log("")
        self.log("=== 结束 ===")
        self.log("状态：" + self.state.summary(self.adapter.tasks))
