# -*- coding: utf-8 -*-
"""小米浏览器 / 小米视频「任务中心」自动化

支持两个 App：
  - 小米浏览器 com.android.browser
  - 小米视频   com.miui.video
（两者用的是同一套 TaskCenterActivity）

================================================================ 任务分类
✅ 可自动（点一下就好）：
   - 按钮「去领取」    -> 直接领金币，点完即到账
   - 按钮「去打卡」    -> 进打卡页，签到通常已完成，返回即可
   - 按钮「去浏览」    -> 浏览15秒，需点「立即跳转」再停留

❌ 不做（明确跳过并说明原因）：
   - 按钮「继续下载」「打开领取」「下载」 -> 需要真实下载安装 App
   - 按钮「去观看」                      -> 看视频太久

================================================================ 实测确认
- 「去领取」点击后金币 +28，弹出「再看10s得更多金币」
  -> 这是诱导弹窗，必须点右上角 X 关掉，不要点它
- 「去打卡」进入二级页，每日签到显示「已签到」，无需操作
- 「继续下载」必须真的下载安装 App，无法自动化

用法：
  python miui_browser.py scan    # 看任务列表
  python miui_browser.py run     # 自动执行
"""
import subprocess, sys, os, re, time, random

ADB = r"D:\software\scrcpy\adb.exe"
WORK = r"D:\software\scrcpy\_auto"
os.makedirs(WORK, exist_ok=True)

BROWSE_WAIT = 20
TARGET_PKGS = ("com.android.browser", "com.miui.video")

# 按钮 -> 动作
BTN_ACTIONS = {
    "去领取": "claim",      # 直接领
    "去打卡": "checkin",    # 进打卡页
    "去浏览": "browse",     # 浏览任务
    "去体验": "browse",
}
# 明确跳过的按钮（附原因）
BTN_SKIP_REASON = {
    "继续下载": "需要下载安装App",
    "打开领取": "需要下载安装App",
    "下载": "需要下载安装App",
    "去观看": "看视频太久",
}
# 诱导弹窗按钮（点了会看更多视频，不能点）
TRAP_BTNS = ("再看10s", "再看1分", "再看得", "看视频得更多")


def sh(cmd, timeout=45):
    return subprocess.run([ADB, "shell", cmd], capture_output=True, text=True,
                          timeout=timeout, encoding="utf-8", errors="replace")


def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def dump_nodes(retries=2):
    remote = "/sdcard/_mi.xml"
    local = os.path.join(WORK, "_mi.xml")
    for attempt in range(retries):
        sh("rm -f %s" % remote)
        if os.path.exists(local):
            try:
                os.remove(local)
            except Exception:
                pass
        r = sh("uiautomator dump %s" % remote, timeout=50)
        if "dumped to" not in (r.stdout or "") + (r.stderr or ""):
            if attempt + 1 < retries:
                time.sleep(0.8)
            continue
        subprocess.run([ADB, "pull", remote, local], capture_output=True, timeout=30)
        sh("rm -f %s" % remote)
        if os.path.exists(local):
            break
    if not os.path.exists(local):
        return []
    try:
        with open(local, encoding="utf-8", errors="replace") as f:
            s = f.read()
    except Exception:
        return []
    out, seen = [], set()
    for m in re.finditer(r"<node([^>]*)>", s):
        a = m.group(1)
        bm = re.search(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', a)
        if not bm:
            continue
        x1, y1, x2, y2 = map(int, bm.groups())
        if x2 <= x1 or y2 <= y1:
            continue
        tm = re.search(r'text="([^"]*)"', a)
        t = (tm.group(1) if tm else "").strip()
        dm = re.search(r'content-desc="([^"]*)"', a)
        d = (dm.group(1) if dm else "").strip()
        k = (t, d, x1, y1)
        if k in seen:
            continue
        seen.add(k)
        out.append({"t": t, "d": d, "cx": (x1 + x2) // 2, "cy": (y1 + y2) // 2,
                    "w": x2 - x1, "h": y2 - y1,
                    "clk": 'clickable="true"' in a})
    return out


def foreground():
    r = sh("dumpsys activity activities | grep -m1 topResumedActivity")
    m = re.search(r"(com\.[\w.]+)/([\w.$]+)", (r.stdout or ""))
    return (m.group(1), m.group(2)) if m else ("?", "?")


def tap(x, y, jitter=4):
    sh("input tap %d %d" % (int(x) + random.randint(-jitter, jitter),
                            int(y) + random.randint(-jitter, jitter)))


def in_task_center():
    pkg, act = foreground()
    return pkg in TARGET_PKGS and "TaskCenter" in (act or "")


def get_coins():
    """抓金币余额。两个 App 格式不同，都试。"""
    for n in dump_nodes():
        t = n["t"] or ""
        m = re.search(r"金币收益\s*(\d+)", t)
        if m:
            return int(m.group(1))
    # 小米视频的格式：大数字单独一行
    for n in dump_nodes():
        t = (n["t"] or "").strip()
        if t.isdigit() and len(t) >= 3:
            v = int(t)
            if 100 < v < 10_000_000:
                return v
    return None


def find_clk(nodes, texts, exclude=()):
    """找可点且文字匹配的元素。"""
    for n in nodes:
        if not n["clk"]:
            continue
        blob = (n["t"] or "") + (n["d"] or "")
        if any(e in blob for e in exclude):
            continue
        for kw in texts:
            if kw in blob:
                return n
    return None


def close_popups():
    """关掉所有弹窗。关键是识别「再看10s」这种诱导弹窗，
    必须点X或按返回，绝不能点它本身。"""
    handled = 0
    for _ in range(4):
        nodes = dump_nodes()
        if not nodes:
            break

        # 诱导弹窗：有「再看XXs得更多金币」这类按钮
        trap = find_clk(nodes, TRAP_BTNS)
        if trap:
            # 找弹窗右上角的关闭 X（在弹窗上方偏右）
            closed = False
            for n in nodes:
                if not n["clk"]:
                    continue
                t = (n["t"] or "") + (n["d"] or "")
                if t in ("关闭", "close", "×") or "关闭" in t:
                    log("    点关闭按钮关掉诱导弹窗")
                    tap(n["cx"], n["cy"])
                    closed = True
                    time.sleep(2)
                    handled += 1
                    break
            if closed:
                continue
            # 没找到关闭按钮，按返回
            log("    按下返回关掉诱导弹窗")
            sh("input keyevent KEYCODE_BACK")
            time.sleep(2)
            handled += 1
            continue

        # 普通金币/奖励弹窗
        if any("恭喜获得" in (n["t"] or "") for n in nodes):
            n = find_clk(nodes, ("我知道了", "继续访问", "继续做任务",
                                 "做其它任务", "确定"))
            if n:
                log("    关弹窗「%s」" % (n["t"] or n["d"])[:16])
                tap(n["cx"], n["cy"])
                time.sleep(2)
                handled += 1
                continue
            # 兜底按返回
            sh("input keyevent KEYCODE_BACK")
            time.sleep(2)
            handled += 1
            continue

        # 跳转确认
        if any("即将跳转" in (n["t"] or "") for n in nodes):
            n = find_clk(nodes, ("立即跳转", "立即打开"))
            if n:
                log("    点「%s」跳转" % (n["t"] or n["d"])[:14])
                tap(n["cx"], n["cy"])
                time.sleep(2)
                handled += 1
                continue

        break
    return handled


def parse_tasks(nodes):
    """解析任务列表。返回 [{name, btn, action, reason, cx, cy, skip}]"""
    all_btns = dict(BTN_ACTIONS)
    all_btns.update({k: "skip" for k in BTN_SKIP_REASON})

    tasks = []
    for n in nodes:
        btn = (n["t"] or n["d"] or "").strip()
        if not btn or not n["clk"] or btn not in all_btns:
            continue

        # 找任务名：同行左侧长文本
        name, best = "", 0
        for m in nodes:
            if abs(m["cy"] - n["cy"]) > 80 or m["cx"] > n["cx"]:
                continue
            mt = m["t"]
            if not mt or len(mt) < 5:
                continue
            if re.match(r"^(最高|版本|coin|¥|金币收益|现金收益|right_arrow|capital|interests)", mt):
                continue
            if "有限公司" in mt or "科技" in mt or "传播" in mt:
                continue
            if mt.strip().isdigit():
                continue
            if len(mt) > best:
                best, name = len(mt), mt
        if not name:
            for m in nodes:
                if m["cy"] < n["cy"] and 0 < n["cy"] - m["cy"] < 150:
                    mt = m["t"]
                    if not mt or len(mt) < 5:
                        continue
                    if re.match(r"^(最高|版本|coin|金币收益|现金收益)", mt):
                        continue
                    if "有限公司" in mt or "科技" in mt:
                        continue
                    if mt.strip().isdigit():
                        continue
                    if len(mt) > best:
                        best, name = len(mt), mt

        action = all_btns[btn]
        reason = BTN_SKIP_REASON.get(btn, "")
        tasks.append({
            "name": name, "btn": btn, "action": action,
            "reason": reason, "cx": n["cx"], "cy": n["cy"],
            "skip": action == "skip",
        })
    return tasks


def btn_at(nodes, t):
    """读回任务当前按钮状态。"""
    for n in nodes:
        if not n["clk"]:
            continue
        if abs(n["cy"] - t["cy"]) < 110 and abs(n["cx"] - t["cx"]) < 110:
            return (n["t"] or n["d"] or "").strip()
    return ""


def do_claim(t):
    """「去领取」：点一下领金币。

    验证优先级：按钮变化 > 金币增加。
    实测「去领取」点完会变成「去预约」（今日已领），
    这个按钮变化是最可靠的判据；金币可能因页面切换读不到。
    """
    c0 = get_coins()
    log("    金币: %s" % c0)
    tap(t["cx"], t["cy"])
    time.sleep(3)
    close_popups()
    time.sleep(1)

    nodes = dump_nodes()
    new_btn = btn_at(nodes, t)
    c1 = get_coins()

    log("    按钮: %r -> %r" % (t["btn"], new_btn))
    if c1 is not None:
        log("    金币: %s -> %s" % (c0, c1))

    # 判据1：按钮变了（去领取 -> 去预约/已领取）
    if new_btn and new_btn != t["btn"]:
        log("    ✓ 成功（按钮已变化）")
        return True
    # 判据2：金币增加
    if c0 is not None and c1 is not None and c1 > c0:
        log("    ✓ 成功（金币 +%d）" % (c1 - c0))
        return True
    # 按钮消失也视为完成
    if not new_btn:
        log("    ✓ 成功（按钮已消失）")
        return True
    log("    ✗ 按钮仍为 %r，未成功" % new_btn)
    return False


def do_checkin(t):
    """「去打卡」：进打卡页，签到通常已完成。

    实测：打卡页有「今日打卡任务 1/2」子任务列表，
    每日签到一般显示「已签到」。判断标准：
      - 见到「已签到」 = 成功
      - 见到「点击签到按钮」但没签到 = 尝试点
      - 都不见 = 无法确认
    """
    tap(t["cx"], t["cy"])
    time.sleep(3)
    close_popups()
    nodes = dump_nodes()

    # 先看是否已签到
    if any("已签到" in (x["t"] or "") for x in nodes):
        log("    ✓ 已签到")
        signed = True
    else:
        signed = False
        # 尝试点签到
        n = find_clk(nodes, ("点击签到", "立即签到", "签到"))
        if n:
            log("    点「%s」" % (n["t"] or n["d"])[:12])
            tap(n["cx"], n["cy"])
            time.sleep(3)
            close_popups()
            nodes = dump_nodes()
            signed = any("已签到" in (x["t"] or "") for x in nodes)
            log("    %s" % ("✓ 签到成功" if signed else "未确认签到"))
        else:
            log("    打卡页无签到按钮，可能已完成")
            signed = True  # 没有待签到的，视为完成

    # 返回主任务中心
    for _ in range(4):
        if in_task_center():
            break
        sh("input keyevent KEYCODE_BACK")
        time.sleep(2)
    return signed


def do_browse(t):
    """浏览任务：点按钮 -> 立即跳转 -> 停留 -> 返回。"""
    tap(t["cx"], t["cy"])
    time.sleep(3)
    close_popups()

    if in_task_center():
        log("    未跳转，需要二次点击")
        nodes = dump_nodes()
        n = find_clk(nodes, ("立即跳转", "立即打开", "去浏览", "去体验"))
        if n:
            tap(n["cx"], n["cy"])
            time.sleep(3)
            close_popups()

    if not in_task_center():
        pkg, _ = foreground()
        log("    已跳转 %s，停留 %ds" % (pkg, BROWSE_WAIT))
        time.sleep(BROWSE_WAIT)
        # 返回
        for _ in range(5):
            if in_task_center():
                break
            sh("input keyevent KEYCODE_BACK")
            time.sleep(2)
        if not in_task_center():
            log("    退不出，HOME + 重开")
            pkg0, _ = foreground()
            sh("input keyevent KEYCODE_HOME")
            time.sleep(1)
            sh("monkey -p %s -c android.intent.category.LAUNCHER 1" % pkg0)
            time.sleep(4)
        time.sleep(2)
        close_popups()
        log("    ✓ 浏览完成")
        return True

    log("    ✗ 始终未跳转")
    return False


def cmd_scan():
    if not in_task_center():
        log("不在任务中心（当前: %s）" % (foreground(),))
        return
    nodes = dump_nodes()
    print("App: %s" % foreground()[0])
    print("金币: %s" % get_coins())
    tasks = parse_tasks(nodes)
    print("任务数: %d\n" % len(tasks))
    for t in tasks:
        if t["skip"]:
            print("  SKIP  %-30r btn=%-8r 原因: %s" %
                  (t["name"][:28], t["btn"], t["reason"]))
        else:
            print("  DO    %-30r btn=%-8r %s" %
                  (t["name"][:28], t["btn"], t["action"]))


def cmd_run():
    if not in_task_center():
        log("不在任务中心（当前: %s）" % (foreground(),))
        return

    log("=== 开始 ===")
    log("App: %s  金币: %s" % (foreground()[0], get_coins()))
    close_popups()

    ok_cnt, fail_cnt, skip_cnt = 0, 0, 0
    nodes = dump_nodes()
    tasks = parse_tasks(nodes)

    for t in tasks:
        log("")
        log("[%s] btn=%s" % (t["name"][:30], t["btn"]))
        if t["skip"]:
            log("  SKIP - %s" % t["reason"])
            skip_cnt += 1
            continue

        # 每次操作前清弹窗
        close_popups()

        if t["action"] == "claim":
            ok = do_claim(t)
        elif t["action"] == "checkin":
            ok = do_checkin(t)
        elif t["action"] == "browse":
            ok = do_browse(t)
        else:
            log("  ? 未知动作")
            ok = False

        if ok:
            ok_cnt += 1
        else:
            fail_cnt += 1
        time.sleep(random.uniform(2, 4))

    log("")
    log("=== 结束 ===")
    log("成功 %d / 失败 %d / 跳过 %d" % (ok_cnt, fail_cnt, skip_cnt))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "scan"
    if cmd == "scan":
        cmd_scan()
    elif cmd == "run":
        cmd_run()
    else:
        print("命令: scan | run")
