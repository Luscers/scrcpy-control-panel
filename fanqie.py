# -*- coding: utf-8 -*-
"""番茄免费小说「赚钱」页 —— 四个任务的自动化

用户要求只做这四个：
  1. 红包10连开
  2. 喝水赚金币
  3. 看听读（边听边读赚金币）
  4. 看视频赚金币

共同逻辑：点进去后如果需要看视频，就等待倒计时结束再退出。

================================================================ 实测确认的流程
【红包10连开】@BulletContainerActivity
  点「开」@(540,1260)
  → 弹窗「选择红包奖励」：左 80金币(直接) / 右 186金币(看视频)
     选右侧 @(780,1370)
  → 广告页等倒计时 → 「领取成功」→ 点 X @(1006,124)
  → 弹窗「再看XX秒可领奖励」：继续观看 @(540,1304) / 坚持退出 @(540,1434)
     策略 B（用户选）：多点几次「继续观看」拿更多，最后「坚持退出」
  → 回红包页，进度 +1
  实测：1/10 → 7/10，金币 188 → 5739

【喝水赚金币】@BulletContainerActivity
  底部大按钮「看视频补领 XXX 金币」@(540, 2094)
  → 广告页等倒计时 → 「领取成功」→ 点 X / 坚持退出
  → 金币自动到账，「今日已赚」增加，水滴变绿勾，自动切换到下一个时段
  实测：446金币成功入账，页面自动切到下一个时段

================================================================ 关键技术
- 番茄是自绘界面，uiautomator 抓不到任何按钮
- 用 Windows 自带 OCR（ocr_win.py）识别任务名和按钮位置
- 广告页也抓不到元素，用「橙色像素检测」判断倒计时是否结束

用法：
  python fanqie.py redpack     # 红包10连开
  python fanqie.py water       # 喝水赚金币（连续补领所有时段）
  python fanqie.py listen      # 看听读
  python fanqie.py video       # 看视频赚金币
  python fanqie.py all         # 依次跑四个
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

PKG = "com.dragon.read"

# ---- 实测坐标 ----
REDPACK_OPEN = (540, 1260)          # 红包页「开」按钮
REDPACK_PICK_VIDEO = (780, 1370)    # 「选186金币(看视频)」
AD_X_CLOSE = (1006, 124)            # 广告右上角 X
AD_CONTINUE = (540, 1304)           # 「继续观看」
AD_INSIST_EXIT = (540, 1434)        # 「坚持退出」
AD_DIALOG_X = (540, 1638)           # 弹窗圆圈X
WATER_CLAIM = (540, 2094)           # 喝水页「看视频补领 XXX 金币」

MAX_ADS_PER_ROUND = 3               # 每个红包最多看几个视频


# ================================================================ 基础
def sh(cmd, timeout=45):
    return subprocess.run([ADB, "shell", cmd], capture_output=True, text=True,
                          timeout=timeout, encoding="utf-8", errors="replace")


def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def tap(x, y, jitter=3):
    sh("input tap %d %d" % (int(x) + random.randint(-jitter, jitter),
                            int(y) + random.randint(-jitter, jitter)))


def swipe(y1, y2, dur=350):
    sh("input swipe %d %d %d %d %d" % (540, y1, 540, y2, dur))


def foreground():
    r = sh("dumpsys activity activities | grep -m1 topResumedActivity")
    m = re.search(r"(com\.[\w.]+)/([\w.$]+)", (r.stdout or ""))
    return (m.group(1), m.group(2)) if m else ("?", "")


def shot(name="_fq"):
    remote = "/sdcard/%s.png" % name
    local = os.path.join(WORK, "%s.png" % name)
    sh("screencap -p %s" % remote)
    subprocess.run([ADB, "pull", remote, local], capture_output=True, timeout=30)
    sh("rm -f %s" % remote)
    return local if os.path.exists(local) else None


def in_fanqie():
    return foreground()[0] == PKG


def current_window():
    """读取 mCurrentFocus 的真实窗口 activity。

    topResumedActivity 有时是 StubSingleTaskActivity1（广告SDK残留），
    但实际显示的是别的窗口（如直播间）。用 mCurrentFocus 更准。
    """
    r = sh("dumpsys window | grep -m1 mCurrentFocus")
    m = re.search(r"([\w.]+)/([\w.$]+)", (r.stdout or ""))
    return (m.group(1), m.group(2)) if m else ("?", "")


def is_live_page():
    """判断是否卡在直播间页面（广告里可能跳直播）。"""
    act = (current_window()[1] or "")
    return "LivePlayer" in act or "live" in act.lower()


def is_ad_page():
    """是否还在广告相关页面（激励视频 / 直播间 / Stub）。"""
    a = (current_window()[1] or "").lower()
    t = (foreground()[1] or "").lower()
    if "excitingvideo" in a or "excitingvideo" in t:
        return True
    if "xs liveplayer" in a or "liveplayer" in a:
        return True
    if "stubsingletask" in t:
        return True
    return False


def is_redpack_page():
    return "BulletContainer" in (foreground()[1] or "")


def ensure_fanqie():
    if in_fanqie():
        return True
    log("    HOME + 重开番茄")
    sh("input keyevent KEYCODE_HOME")
    time.sleep(1)
    sh("monkey -p %s -c android.intent.category.LAUNCHER 1" % PKG)
    time.sleep(4)
    return in_fanqie()


# ================================================================ OCR
def _ocr():
    if ocr_win is None:
        return []
    return ocr_win.ocr_screen()


def find_task_by_ocr(name_keyword, max_scroll=8,
                     btn_keywords=("立即领取", "立即补领", "去听读", "去领取",
                                   "去阅读", "去观看", "领红包")):
    """用 OCR 找任务名，返回 (任务行, 按钮行)。"""
    if ocr_win is None:
        log("    OCR 不可用")
        return None, None

    if not in_fanqie():
        ensure_fanqie()

    # 回顶部
    for _ in range(6):
        swipe(700, 2000, 220)
        time.sleep(0.35)
    time.sleep(1)

    for step in range(max_scroll):
        lines = _ocr()
        task = ocr_win.find_task(lines, name_keyword)
        if task:
            btn = ocr_win.find_button_near(lines, task, keywords=btn_keywords)
            log("    找到「%s」y=%d，按钮=%s" %
                (ocr_win.norm(task["text"])[:20], task["y"],
                 (ocr_win.norm(btn["text"])[:12] + "@(%d,%d)" % (btn["x"], btn["y"]))
                 if btn else "无"))
            return task, btn
        swipe(1500, 900, 400)
        time.sleep(1.3)

    log("    滚动 %d 屏未找到「%s」" % (max_scroll, name_keyword))
    return None, None


# ================================================================ 广告处理
def ad_status_from_shot():
    """用橙色像素判断广告是否还在倒计时。

    实测：倒计时中右上角有橙色圆点，结束后变成「领取成功」无橙点。
    """
    p = shot("_adst")
    if not p:
        return "unknown"
    try:
        from PIL import Image
        im = Image.open(p).convert("RGB")
        crop = im.crop((620, 60, 820, 140))
        px = list(crop.getdata())
        if not px:
            return "unknown"
        orange = sum(1 for r, g, b in px
                     if r > 200 and 120 < g < 200 and b < 100)
        return "counting" if orange / len(px) > 0.08 else "ready"
    except Exception:
        return "unknown"


def wait_ad_finish(max_wait=70):
    """等广告倒计时结束。"""
    log("    等广告倒计时（最长%ds）..." % max_wait)
    t0 = time.time()
    time.sleep(8)
    while time.time() - t0 < max_wait:
        if not is_ad_page():
            log("    广告页已退出（%.0fs）" % (time.time() - t0))
            return True
        if ad_status_from_shot() == "ready":
            log("    ✓ 检测到「领取成功」（%.0fs）" % (time.time() - t0))
            time.sleep(1)
            return True
        time.sleep(3)
    log("    超时 %.0fs" % max_wait)
    return False


def close_ad(max_loop=8):
    """关闭广告并处理多层弹窗（含直播间），回到番茄。"""
    for i in range(max_loop):
        # 直播页单独处理
        if is_live_page():
            log("    关闭直播间")
            tap(1016, 160)
            time.sleep(2)
            if is_live_page():
                sh("input keyevent KEYCODE_BACK")
                time.sleep(2)
            continue
        if not is_ad_page():
            return True
        # 右上角 X
        tap(AD_X_CLOSE[0], AD_X_CLOSE[1])
        time.sleep(2)
        if not is_ad_page():
            return True
        # 「坚持退出」
        tap(AD_INSIST_EXIT[0], AD_INSIST_EXIT[1])
        time.sleep(2)
        if not is_ad_page():
            return True
        # 弹窗中间 X
        tap(AD_DIALOG_X[0], AD_DIALOG_X[1])
        time.sleep(2)
        if not is_ad_page():
            return True

    for _ in range(3):
        sh("input keyevent KEYCODE_BACK")
        time.sleep(2)
        if not is_ad_page():
            return True
    return in_fanqie()


def handle_ad_chain(max_ads=MAX_ADS_PER_ROUND):
    """处理一个任务的广告链（红包含多段，喝水通常一段）。"""
    ads = 0
    for i in range(max_ads):
        # 先检查是否卡在直播间
        if is_live_page():
            log("    检测到直播间，关闭")
            tap(1016, 160)
            time.sleep(2)
            if is_live_page():
                sh("input keyevent KEYCODE_BACK")
                time.sleep(2)

        ok = wait_ad_finish(70)
        ads += 1
        log("    看完第 %d 个视频（%s）" % (ads, "正常" if ok else "超时"))

        # 看完后再检查一次直播页
        if is_live_page():
            log("    广告后进直播间，关闭")
            tap(1016, 160)
            time.sleep(2)

        tap(AD_X_CLOSE[0], AD_X_CLOSE[1])
        time.sleep(2)
        if not is_ad_page():
            break

        if i < max_ads - 1:
            log("    点「继续观看」再看")
            tap(AD_CONTINUE[0], AD_CONTINUE[1])
            time.sleep(3)
            if is_ad_page():
                continue

        log("    点「坚持退出」")
        tap(AD_INSIST_EXIT[0], AD_INSIST_EXIT[1])
        time.sleep(3)
        if not is_ad_page():
            break
        tap(AD_DIALOG_X[0], AD_DIALOG_X[1])
        time.sleep(2)
        if not is_ad_page():
            break

    if is_ad_page():
        close_ad()
    log("    共看 %d 个视频" % ads)
    return in_fanqie()


# ================================================================ 红包10连开
def do_redpack_once():
    """开一个红包（走看视频拿更多）。"""
    log("    点「开」")
    tap(REDPACK_OPEN[0], REDPACK_OPEN[1])
    time.sleep(4)

    if is_ad_page():
        log("    直接进广告")
        return handle_ad_chain()

    log("    选「看视频领更多」")
    tap(REDPACK_PICK_VIDEO[0], REDPACK_PICK_VIDEO[1])
    time.sleep(3)
    if is_ad_page():
        return handle_ad_chain()

    # B型弹窗：已给基础奖励，问要不要看视频再多
    log("    尝试「看视频再得」")
    tap(540, 1462)
    time.sleep(3)
    if is_ad_page():
        return handle_ad_chain()

    log("    未进广告，关弹窗领基础奖励")
    tap(540, 1770)
    time.sleep(2)
    return True


def goto_redpack(max_scroll=8):
    """用 OCR 找「红包10连开」并进入。"""
    if is_redpack_page():
        return True
    if not in_fanqie():
        ensure_fanqie()

    task, btn = find_task_by_ocr("红包10连开", max_scroll=max_scroll)
    if not task:
        return False
    if btn:
        tap(btn["x"], btn["y"])
    else:
        tap(1000, task["y"])
    time.sleep(4)
    return is_redpack_page()


def cmd_redpack(rounds=10):
    log("=== 红包10连开 ===")
    ok = 0
    for i in range(rounds):
        log("--- 第 %d 轮 ---" % (i + 1))
        if not goto_redpack():
            log("    导航失败，停止")
            break
        try:
            if do_redpack_once():
                ok += 1
        except Exception as e:
            log("    出错: %s" % e)
        time.sleep(2)
        # 已开完会离开红包页
        if not is_redpack_page():
            log("    已离开红包页，可能开完了")
            break
    log("=== 红包完成 %d 个 ===" % ok)


# ================================================================ 喝水赚金币
def in_water_page():
    """判断是否已在「喝水赚金币」页面内部。

    标识：页面同时有「今日已赚」和「看视频补领」。
    """
    if ocr_win is None:
        return False
    lines = _ocr()
    has_earned = any("今日已赚" in ocr_win.norm(x.get("text")) for x in lines)
    has_claim = any("看视频补领" in ocr_win.norm(x.get("text")) for x in lines)
    return has_earned and has_claim


def water_claim_once():
    """在喝水页点一次「看视频补领」，返回是否成功进入广告。"""
    tap(WATER_CLAIM[0], WATER_CLAIM[1])
    time.sleep(4)
    return is_ad_page() or is_live_page()


def read_water_earned():
    """从 OCR 读「今日已赚 X 金币」。"""
    if ocr_win is None:
        return None
    lines = _ocr()
    for ln in lines:
        t = ocr_win.norm(ln.get("text"))
        m = re.search(r"今日已赚(\d+)", t)
        if m:
            return int(m.group(1))
    return None


def cmd_water(max_rounds=8):
    """喝水赚金币：连续补领所有时段。"""
    log("=== 喝水赚金币 ===")
    if not in_fanqie():
        ensure_fanqie()

    # 先判断是否已在喝水页内部
    if in_water_page():
        log("    已在喝水页内部，直接开始补领")
    else:
        task, btn = find_task_by_ocr("喝水赚金币", max_scroll=8)
        if not task:
            log("    没找到喝水任务")
            return
        if btn:
            tap(btn["x"], btn["y"])
        else:
            tap(1000, task["y"])
        time.sleep(4)

    ok = 0
    for i in range(max_rounds):
        log("--- 第 %d 次补领 ---" % (i + 1))
        earned_before = read_water_earned()
        log("    当前今日已赚: %s" % earned_before)

        if not water_claim_once():
            log("    没进广告，可能所有时段都领完了")
            break

        handle_ad_chain(max_ads=1)
        time.sleep(2)

        earned_after = read_water_earned()
        log("    补领后今日已赚: %s" % earned_after)
        if earned_before is not None and earned_after is not None:
            if earned_after > earned_before:
                log("    ✓ 成功 +%d" % (earned_after - earned_before))
                ok += 1
            else:
                log("    ✗ 金币未增加")
                break
        else:
            ok += 1
        time.sleep(2)

    log("=== 喝水完成 %d 次 ===" % ok)


# ================================================================ 看听读
def cmd_listen(max_rounds=6):
    """看听读：处理聚合模块里的所有可领项。

    模块结构：
      标题「看听读最高赚XXXX金币」
      金币袋「点击领XXX」
      「领取」x N（已攒够的）
      「看视频多赚XXX金币」（去看视频）
      「去阅读」「去听书」「看短剧」
    """
    log("=== 看听读 ===")
    if not in_fanqie():
        ensure_fanqie()

    if not goto_earn_top():
        log("    无法回到赚钱页")
        return

    # 1) 先找模块标题，确认位置
    lines = _ocr()
    task = ocr_win.find_task(lines, "看听读")
    if not task:
        log("    当前屏没有看听读模块")
        return
    base_y = task["y"]
    log("    看听读模块 y≈%d" % base_y)

    ok = 0
    for rnd in range(max_rounds):
        log("--- 第 %d 轮 ---" % (rnd + 1))
        lines = _ocr()
        task = ocr_win.find_task(lines, "看听读")
        if not task:
            log("    模块已不可见，结束")
            break
        ty = task["y"]

        # a) 点所有「领取」（已攒够的金币袋）
        claimed = 0
        for ln in lines:
            t = ocr_win.norm(ln.get("text"))
            if t == "领取" and abs(ln["y"] - ty) < 400:
                log("    点「领取」@(%d,%d)" % (ln["x"], ln["y"]))
                tap(ln["x"], ln["y"])
                time.sleep(3)
                # 弹出「看视频膨胀」→ 选看视频
                handle_expand_dialog()
                claimed += 1
                break   # 每轮只点一个，重新 OCR 后再继续

        if claimed:
            ok += 1
            time.sleep(2)
            continue

        # b) 找「去看视频」/「看视频多赚」
        vid = None
        for ln in lines:
            t = ocr_win.norm(ln.get("text"))
            if ("看视频" in t and ("多赚" in t or "去看" in t)) or t.startswith("去看视频"):
                if abs(ln["y"] - ty) < 500:
                    vid = ln
                    break
        if vid:
            log("    点「%s」@(%d,%d)" % (ocr_win.norm(vid["text"])[:14], vid["x"], vid["y"]))
            tap(vid["x"], vid["y"])
            time.sleep(4)
            if is_ad_page() or is_live_page():
                handle_ad_chain(max_ads=1)
                ok += 1
                time.sleep(2)
                continue

        # c) 金币袋「点击领XXX」
        bag = None
        for ln in lines:
            t = ocr_win.norm(ln.get("text"))
            if t.startswith("点击领"):
                bag = ln
                break
        if bag:
            log("    点金币袋「%s」" % ocr_win.norm(bag["text"])[:12])
            tap(bag["x"], bag["y"])
            time.sleep(3)
            handle_expand_dialog()
            ok += 1
            time.sleep(2)
            continue

        log("    没有可处理的项目了")
        break

    log("=== 看听读完成 %d 项 ===" % ok)


def handle_expand_dialog():
    """处理「已获得XXX金币 看视频膨胀为YYY金币」弹窗。

    实测：按钮「看视频领 YYY 金币」在 @(540,1455)。
    """
    time.sleep(1)
    lines = _ocr()
    has_expand = any("膨胀" in ocr_win.norm(x.get("text")) for x in lines)
    if not has_expand:
        return False
    log("    弹窗提示可膨胀，点「看视频领」")
    tap(540, 1455)
    time.sleep(4)
    if is_ad_page() or is_live_page():
        handle_ad_chain(max_ads=1)
        return True
    # 没进广告，点 X 关掉
    tap(540, 1668)
    time.sleep(2)
    return False


def goto_earn_top():
    """回到赚钱页顶部。"""
    if not in_fanqie():
        ensure_fanqie()
    tap(540, 2269)
    time.sleep(2)
    for _ in range(6):
        swipe(700, 2000, 220)
        time.sleep(0.35)
    time.sleep(1)
    return True


# ================================================================ 看视频赚金币
def cmd_video(max_rounds=5):
    log("=== 看视频赚金币 ===")
    if not in_fanqie():
        ensure_fanqie()

    for i in range(max_rounds):
        log("--- 第 %d 轮 ---" % (i + 1))
        task, btn = find_task_by_ocr("看视频赚金币", max_scroll=6,
                                     btn_keywords=("立即领取", "去领取", "去观看"))
        if not task:
            log("    没找到看视频任务")
            break
        if not btn:
            log("    没有可点的按钮，跳过")
            break
        log("    点「%s」@(%d,%d)" %
            (ocr_win.norm(btn["text"])[:10], btn["x"], btn["y"]))
        tap(btn["x"], btn["y"])
        time.sleep(4)

        if is_ad_page():
            handle_ad_chain(max_ads=1)
        else:
            log("    未进广告，检查是否有弹窗")
            close_ad()
        time.sleep(2)

    log("=== 看视频结束 ===")


# ================================================================ 入口
def cmd_all():
    log("=== 依次执行四个任务 ===")
    for fn, nm in ((cmd_redpack, "红包10连开"), (cmd_water, "喝水赚金币"),
                   (cmd_listen, "看听读"), (cmd_video, "看视频赚金币")):
        log("")
        log(">>> %s <<<" % nm)
        try:
            fn()
        except Exception as e:
            log("出错: %s" % e)
        ensure_fanqie()
        time.sleep(3)
    log("")
    log("=== 全部完成 ===")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    if cmd == "redpack":
        cmd_redpack(int(sys.argv[2]) if len(sys.argv) > 2 else 10)
    elif cmd == "water":
        cmd_water()
    elif cmd == "listen":
        cmd_listen()
    elif cmd == "video":
        cmd_video()
    elif cmd == "all":
        cmd_all()
    else:
        print(__doc__)
