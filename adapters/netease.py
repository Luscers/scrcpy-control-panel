# -*- coding: utf-8 -*-
"""网易云音乐「云贝中心」适配器。

任务清单来自 2026-12-16 实测 OCR：

  看视频赚云贝        下方一排「待解锁」红包（点红包看视频）
  打开应用领云贝      汽车之家，打开应用停留 8 秒
  预约领云贝          已预约，倒计时后可领
  分享歌曲            女 分享一首歌曲到站外   （用户：不用管）
  刮卡得云贝          最高 9999 云贝
  好运翻卡            翻 5 张云贝卡片
  扭蛋抽奖            扭蛋抽 1000 云贝，赢黑胶 VIP 年卡
  红包雨              戳戳红包雨
  探索小众歌曲        每首听 50S，每日可听 10 首  （用户：实际 30 秒）
  浏览会员中心        查看会员专属福利，需浏览 15 秒

用户要求做的：浏览会员中心、探索小众歌曲(30s)、打开应用领云贝、
刮卡/翻卡/扭蛋/红包雨等互动、看视频赚云贝
"""
import time

from auto_core import device, screen, tasks as taskmod
from .base import BaseAdapter


class NeteaseAdapter(BaseAdapter):
    name = "netease"
    label = "网易云音乐 · 云贝中心"
    pkg = "com.netease.cloudmusic"

    home_markers = ("做任务得云贝", "云贝中心", "云贝收益")
    button_x = 900
    default_buttons = ("去完成", "去领取", "立即领取", "去预约", "领取",
                       "看视频", "去听", "去听歌", "去浏览",
                       "赚云贝", "去分享")
    dialogs = ("立即跳转", "立即打开", "我知道了", "继续访问",
               "做其它任务", "继续赚", "确定", "允许", "始终允许",
               "继续观看", "立即领取", "看广告额外领")

    # 弹窗处理链（按优先级）：领奖励 → 继续看广告 → 跳到落地页 → 关闭
    # 用户要求：能看到「继续观看 / 看广告额外领」的都继续看下去
    dialog_steps = (
        ("claim", ("立即领取", "收下", "领取奖励", "开心收下"), 3, 2),
        ("continue", ("继续观看", "看广告额外领", "看广告再领",
                      "观看领奖励", "再看一个视频"), 4, 4),
        ("jump_app", ("进入落地页查看详情", "点击跳转APP",
                      "点击跳转第三方应用", "立即获取权益",
                      "点击并停留", "点击广告"), 3, 4),
        ("learn_more", ("了解更多",), 2, 4),
        ("confirm", ("立即跳转", "立即打开", "继续访问"), 2, 3),
        ("allow", ("始终允许", "允许", "同意"), 4, 2),
        ("close_ad", ("放弃奖励", "狠心离开", "换一个", "跳过广告", "关闭广告",
                      "我知道了", "我知道了啦", "以后再说"), 4, 2),
        ("ok", ("确定", "好的"), 2, 2),
    )

    tasks = [
        taskmod.TaskDef("浏览会员中心", match=("浏览会员中心",),
                        buttons=("去完成", "去浏览", "去查看"),
                        action="browse", wait=15),
        taskmod.TaskDef("探索小众歌曲", match=("探索小众歌曲",),
                        buttons=("去听歌", "去完成", "去听"),
                        action="listen", wait=32, max_times=10,
                        extra={"multi": True}),
        taskmod.TaskDef("打开应用领云贝", match=("打开应用领云贝", "打开应用"),
                        buttons=("去完成", "去打开", "立即打开"),
                        action="open_app", wait=10),
        taskmod.TaskDef("刮卡得云贝", match=("刮卡得云贝",),
                        buttons=("赚云贝", "刮刮乐", "去完成", "去刮卡", "立即刮卡"),
                        action="custom:scratch"),
        taskmod.TaskDef("好运翻卡", match=("好运翻卡",),
                        buttons=("赚云贝", "去完成", "去翻卡", "立即翻卡"),
                        action="custom:flip", extra={"strict": True}),
        taskmod.TaskDef("扭蛋抽奖", match=("扭蛋抽奖",),
                        buttons=("赚云贝", "去完成", "去抽奖", "立即抽奖"),
                        action="custom:egg"),
        taskmod.TaskDef("红包雨", match=("红包雨",),
                        buttons=("赚云贝", "去完成", "去抢", "立即领取"),
                        action="custom:rain", extra={"strict": True}),
        taskmod.TaskDef("看视频赚云贝", match=("看视频赚云贝",),
                        buttons=("去完成", "去观看", "看视频", "领取"),
                        action="custom:videobag", extra={"packet": True}),
    ]

    custom_actions = {}

    # ---------------------------------------------------------- 余额
    def read_balance(self, lines):
        """读云贝余额。

        两种显示位置：
          - 页面 header 左上角：云贝图标后面的数字（任意滚动位置都在）
          - 顶部卡片：「云贝收益」下面的数字
        """
        # 先看 header（左上角，y < 260）
        for ln in lines:
            n = ln.get("n", "")
            if ln.get("y", 9999) < 260 and ln.get("x", 9999) < 420 \
                    and n.isdigit() and 2 <= len(n) <= 6:
                return int(n)
        for i, ln in enumerate(lines):
            n = ln.get("n", "")
            if "云贝收益" in n:
                # 同一行可能带数字
                m = None
                import re as _re
                m = _re.search(r"云贝收益.*?(\d{2,7})", n)
                if m:
                    return int(m.group(1))
                # 下一行找纯数字
                for ln2 in lines:
                    if ln2.get("y", 0) > ln.get("y", 0) and \
                            ln2.get("y", 0) - ln.get("y", 0) < 160:
                        n2 = ln2.get("n", "")
                        if n2.isdigit() and len(n2) >= 2:
                            return int(n2)
        return None

    # ---------------------------------------------------------- 自定义动作
    def _register_custom(self):
        a = self

        def scratch(runner, task, btn):
            return _interact(runner, task, btn, ("刮", "刮卡", "开始刮"),
                             clicks=1, wait=4)

        def flip(runner, task, btn):
            return _interact(runner, task, btn, ("翻", "翻卡", "翻开", "点开"),
                             clicks=5, wait=2.5)

        def egg(runner, task, btn):
            return _interact(runner, task, btn, ("抽", "扭蛋", "扭", "立即抽奖"),
                             clicks=2, wait=3)

        def rain(runner, task, btn):
            return _interact(runner, task, btn, ("戳", "红包", "抢", "点"),
                             clicks=10, wait=1.5)

        def videobag(runner, task, btn):
            """看视频赚云贝：页面里那排红包。点它 → 看广告 → 返回。"""
            device.tap(btn["x"], btn["y"])
            time.sleep(4)
            runner.handle_dialogs()
            time.sleep(task.wait if task.wait > 5 else 30)
            runner.handle_dialogs()
            return runner.ensure_home()

        self.custom_actions = {
            "scratch": scratch, "flip": flip, "egg": egg,
            "rain": rain, "videobag": videobag,
        }


def _interact(runner, task, btn, keywords, clicks=3, wait=2.5):
    """通用互动：进入后反复点关键词按钮，最后收尾领取。"""
    from auto_core import actions
    return actions.act_interact(runner, task, btn, keywords, clicks=clicks, wait=wait)


def make():
    a = NeteaseAdapter()
    a._register_custom()
    return a
