# -*- coding: utf-8 -*-
"""适配器基类：一个 App 只需要提供这些数据 + 少量自定义方法。"""
import re


class BaseAdapter:
    name = "base"
    label = "?"
    pkg = "?"
    tasks = []
    default_buttons = ("去完成", "去领取", "去查看", "去体验", "立即领取")
    dialogs = ("立即跳转", "立即打开", "我知道了", "继续访问",
               "做其它任务", "继续赚", "确定", "允许", "始终允许")
    button_x = 900
    custom_actions = {}

    # 任务页特征文字（OCR 命中任一即认为在任务页）
    home_markers = ()

    def is_home_window(self):
        from auto_core import device
        return device.foreground_pkg() == self.pkg

    def is_home(self, lines):
        joined = "|".join(ln.get("n", "") for ln in lines)
        return self.is_home_window() and any(m in joined for m in self.home_markers)

    def read_balance(self, lines):
        """从 OCR 读当前余额（数字）。读不到返回 None。"""
        return None
