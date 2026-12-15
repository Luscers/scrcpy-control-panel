# -*- coding: utf-8 -*-
"""支付宝「金豆夺宝」浏览任务自动化

用户要求：只做浏览类任务，其他（游戏/充值/下单等）都不做。

实测确认的任务（2026-12-15）：
  ✅ 逛精选页面得大额金豆（X/10） - 浏览15秒即得 +1500
  ✅ 逛一逛精选好物（0/3）        - 浏览15秒即得
  ✅ 浏览精选商品（0/5）          - 浏览15秒即得 +1200
  ✅ 从支付宝首页访问金豆          - 去访问 +1500
  ✅ 逛一逛金豆乐园                - 去访问
  ✅ 逛一逛快手 / 淘宝芭芭农场 / 美团 / 菜鸟 / 点淘
  ❌ 继续玩保卫向日葵 / 我的花园世界 - 玩游戏，跳过
  ❌ 农场文字秀合成10个字           - 需操作，跳过
  ❌ 任意充值得10万支金豆           - 充值，跳过
  ❌ 任意下单领大额肥料             - 下单，跳过
  ❌ 逛好物得肥料类                 - 是肥料不是金豆，跳过

核心流程（实测「逛精选页面」）：
  点「去完成」@(910,1048)
  → 跳转第三方页面（如借呗），页面右下角有「逛一逛15秒得奖励」悬浮入口
  → 等待 15~20 秒，悬浮入口消失即完成
  → 按返回回到任务列表
  → 进度 4/10 → 5/10 ✓

关键：支付宝是 WebView 自绘界面，必须用 OCR（ocr_win.py）识别任务名。
"""
import subprocess, sys, os, re, time, random

ADB = r"D:\software\scrcpy\adb.exe"
WORK = r"D:\software\scrcpy\_auto"
os.makedirs(WORK, exist_ok=True)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import ocr_win
except ImportError:
    ocr_win = None

PKG = "com.eg.android.AlipayGphone"

# 浏览类任务关键词（用户只要求这些）
BROWSE_KEYWORDS = (
    "逛精选页面",
    "逛一逛精选好物",
    "浏览精选商品",
    "浏览精选",
    "逛一逛",
    "从支付宝首页访问金豆",
    "逛精选",
)
# 明确跳过的关键词（游戏/充值/下单/非金豆）
SKIP_KEYWORDS = (
    "玩保卫向日葵", "我的花园世界", "通1次主线关", "通3次主线关",
    "合成10个字", "任意充值", "任意下单", "得肥料", "领肥料",
)
# 按钮文字
BTN_TEXTS = ("去完成", "去访问", "去逛逛", "去看看", "去浏览", "立即领取")
# 浏览等待时长（秒）
BROWSE_WAIT = 20


# ================================================================ 基础
def sh(cmd, timeout=45):
    return subprocess.run([ADB, "shell", cmd], capture_output=True, text=True,
                          timeout=timeout, encoding="utf-8", errors="replace")


def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def tap(x, y, jitter=4):
    sh("input tap %d %d" % (int(x) + random.randint(-jitter, jitter),
                            int(y) + random.randint(-jitter, jitter)))


def swipe(y1, y2, dur=300):
    sh("input swipe %d %d %d %d %d" % (540, y1, 540, y2, dur))


def current_window():
    r = sh("dumpsys window | grep -m1 mCurrentFocus")
    m = re.search(r"([\w.]+)/([\w.$]+)", (r.stdout or ""))
    return (m.group(1), m.group(2)) if m else ("?", "")


def in_alipay():
    return current_window()[0] == PKG


def ensure_alipay():
    if in_alipay():
        return True
    log("    不在支付宝，回到支付宝")
    # 按返回键退出第三方页面
    for _ in range(4):
        if in_alipay():
            return True
        sh("input keyevent KEYCODE_BACK")
        time.sleep(2)
    if not in_alipay():
        log("    回不到支付宝")
        return False
    return True


# ================================================================ OCR
def _ocr():
    if ocr_win is None:
        return []
    return ocr_win.ocr_screen()


def norm(t):
    return ocr_win.norm(t) if ocr_win else (t or "").replace(" ", "")


def find_task_line(lines, keyword):
    """找任务行（包含关键词的 OCR 行）。"""
    for ln in lines:
        t = norm(ln.get("text"))
        if keyword in t:
            return ln
    return None


# 按钮列的位置（实测：1080 宽屏幕，按钮中心 x≈900）
BTN_X = 900


def find_button_near(lines, task_line):
    """找任务行右侧的按钮。

    实测：按钮文字（橙底白字「去完成」）Windows OCR 识别不出来，
    所以 OCR 找不到时用固定列坐标兜底：按钮列 x≈900，y 取任务名行。
    """
    ty = task_line["y"]
    best = None
    for ln in lines:
        t = norm(ln.get("text"))
        if abs(ln["y"] - ty) > 120:
            continue
        if ln["x"] <= task_line["x"]:
            continue
        for kw in BTN_TEXTS:
            if kw in t:
                if best is None or abs(ln["y"] - ty) < abs(best["y"] - ty):
                    best = ln
                break
    if best:
        return best
    # 兜底：按钮列固定 x，y 用任务行（略偏上一点，因为按钮和标题垂直居中）
    return {"text": "去完成(推定)", "x": BTN_X, "y": ty + 20}


# ================================================================ 任务发现
def parse_tasks(lines):
    """从 OCR 结果解析出任务列表。

    返回 [{name, btn, btn_line, skip_reason}]。
    """
    tasks = []
    seen = set()
    for ln in lines:
        t = norm(ln.get("text"))
        if not t:
            continue

        # 判断是否匹配浏览任务（且不匹配跳过任务）
        skip_reason = ""
        matched_kw = None
        for kw in SKIP_KEYWORDS:
            if kw in t:
                skip_reason = kw
                break
        if not skip_reason:
            for kw in BROWSE_KEYWORDS:
                if kw in t:
                    matched_kw = kw
                    break

        if not matched_kw and not skip_reason:
            continue

        # 去重
        key = (ln["y"], round(ln["x"] / 100))
        if key in seen:
            continue
        seen.add(key)

        btn = find_button_near(lines, ln)
        tasks.append({
            "name": t[:30],
            "keyword": matched_kw or skip_reason,
            "line": ln,
            "btn": btn,
            "skip": bool(skip_reason),
            "skip_reason": skip_reason,
        })
    return tasks


def in_gold_home():
    """是否在「金豆夺宝」主页（有「领支金豆」按钮）。"""
    if not in_alipay():
        return False
    lines = _ocr()
    # 「做任务领支金豆」也包含「领支金豆」，要排除掉
    has_home_btn = any(norm(x.get("text")) == "领支金豆" for x in lines)
    has_task_title = any("做任务领支金豆" in norm(x.get("text")) for x in lines)
    return has_home_btn and not has_task_title


def reopen_task_page():
    """从金豆主页点「领支金豆」进入任务页。"""
    lines = _ocr()
    for ln in lines:
        if "领支金豆" in norm(ln.get("text")):
            log("    点「领支金豆」重新进任务页 @(%d,%d)" % (ln["x"], ln["y"]))
            tap(ln["x"], ln["y"])
            time.sleep(4)
            return in_task_page()
    return False


def in_task_page():
    """判断是否在「做任务领支金豆」任务页。

    注意：借呗等子页面包名也是 AlipayGphone，
    所以不能只看包名，要看 OCR 里是否有「做任务领支金豆」。
    """
    if not in_alipay():
        return False
    lines = _ocr()
    return any("做任务领支金豆" in norm(x.get("text")) for x in lines)


def goto_task_page():
    """确保在支付宝金豆夺宝任务页顶部。

    返回是否成功。
    """
    if not in_alipay():
        if not ensure_alipay():
            return False
    # 滚到顶部
    for _ in range(6):
        swipe(700, 2000, 200)
        time.sleep(0.3)
    time.sleep(1)
    return in_task_page()


# ================================================================ 执行
# 记录打不开的任务（本次运行内跳过）
_FAILED_TASKS = set()


def is_load_failed():
    """检测当前页面是否「网页无法打开」。"""
    lines = _ocr()
    return any("网页无法打开" in norm(x.get("text")) for x in lines)


def do_browse_task(task):
    """执行一个浏览任务。返回是否成功。"""
    btn = task["btn"]
    if not btn:
        log("    ⚠️ 没找到按钮，跳过")
        return False

    log("    点「%s」@(%d,%d)" % (norm(btn["text"]), btn["x"], btn["y"]))
    tap(btn["x"], btn["y"])
    time.sleep(4)

    # 检查是否跳到了第三方页面
    win_pkg, win_act = current_window()
    log("    跳转到: %s / %s" % (win_pkg, (win_act or "").split(".")[-1][:30]))

    # 检查页面是否加载失败
    time.sleep(2)
    if is_load_failed():
        log("    ⚠️ 页面加载失败（网页无法打开），跳过")
        _FAILED_TASKS.add(task["name"])
        sh("input keyevent KEYCODE_BACK")
        time.sleep(2)
        return False

    # 等浏览时长
    log("    等 %d 秒（浏览任务）" % BROWSE_WAIT)
    time.sleep(BROWSE_WAIT)

    # 返回任务页：
    #  - 在支付宝内：按返回
    #  - 跳到第三方 App（快手等）：按返回退出该 App
    #  - 退到桌面：重新打开支付宝并回任务页
    for _ in range(6):
        if in_task_page():
            break
        sh("input keyevent KEYCODE_BACK")
        time.sleep(2)
        if in_task_page():
            break
        if not in_alipay():
            log("    已退出支付宝，重新打开")
            sh("monkey -p %s -c android.intent.category.LAUNCHER 1" % PKG)
            time.sleep(4)
            # 打开后可能在首页/金豆主页，需要再导航
            if in_alipay() and not in_task_page() and in_gold_home():
                reopen_task_page()
            elif in_alipay() and not in_task_page():
                # 在支付宝首页，需要点击金豆夺宝入口
                log("    在支付宝首页，尝试回任务页")
                lines = _ocr()
                for ln in lines:
                    if "金豆夺宝" in norm(ln.get("text")):
                        tap(ln["x"], ln["y"])
                        time.sleep(4)
                        break
                if not in_task_page() and in_gold_home():
                    reopen_task_page()
            break

    # 如果回到了金豆主页（不是任务列表），点「领支金豆」重新进任务页
    if not in_task_page() and in_gold_home():
        reopen_task_page()

    if not in_task_page():
        log("    ⚠️ 未自动回到任务页（当前: %s）" % (current_window()[1] or "?").split(".")[-1])
        return False

    time.sleep(2)
    log("    ✓ 浏览完成")
    return True


def cmd_run(max_rounds=20):
    """执行所有浏览类任务。"""
    if not in_alipay():
        log("不在支付宝，请先打开金豆夺宝任务页")
        return

    log("=== 支付宝金豆夺宝 · 浏览任务 ===")

    if not goto_task_page():
        log("不在任务页（找不到「做任务领支金豆」）")
        return

    log("已到任务页顶部，开始扫描")
    done = 0
    for rnd in range(max_rounds):
        lines = _ocr()
        tasks = parse_tasks(lines)

        # 找一个还没做的浏览任务
        target = None
        for t in tasks:
            if t["skip"]:
                log("SKIP [%s]（%s）" % (t["name"][:24], t["skip_reason"]))
                continue
            if t["name"] in _FAILED_TASKS:
                continue
            if t["btn"]:
                target = t
                break

        if not target:
            log("当前屏没有可做的浏览任务，往下滚")
            swipe(1700, 800, 350)
            time.sleep(1.5)
            continue

        log("")
        log("任务: [%s]" % target["name"])
        ok = do_browse_task(target)
        if ok:
            done += 1
        else:
            log("    本次任务未成功，继续下一个")

        # 做完后回到顶部重新扫描（任务列表会变化）
        goto_task_page()
        time.sleep(2)

    log("")
    log("=== 完成 %d 个浏览任务 ===" % done)


def cmd_scan():
    """只看任务列表，不执行。"""
    if not in_alipay():
        log("不在支付宝")
        return
    if not goto_task_page():
        log("不在任务页")
        return

    lines = _ocr()
    tasks = parse_tasks(lines)
    print("任务数: %d" % len(tasks))
    for t in tasks:
        mark = "SKIP" if t["skip"] else "DO  "
        btn = norm(t["btn"]["text"]) if t["btn"] else "?"
        print("  %s %-34r btn=%s" % (mark, t["name"][:32], btn))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    if cmd == "scan":
        cmd_scan()
    elif cmd == "run":
        cmd_run(int(sys.argv[2]) if len(sys.argv) > 2 else 20)
    else:
        print(__doc__)
