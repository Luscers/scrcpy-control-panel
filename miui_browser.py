# -*- coding: utf-8 -*-
"""小米浏览器「任务中心」自动化

实测确认的任务类型（2026-12-13）：

  ✅ 可自动（打开就行）：
    - 浏览15秒加速赚金币（最高4000）→ 点「去浏览」→ 停 15 秒 → 返回
    - 连续打卡拿现金 → 点「去打卡」
    - 唯品会 体验应用（0/4）→ 点「去体验」→ 停留 → 返回

  ❌ 跳过（用户要求）：
    - 看短视频赚超多钱（看 30 秒+视频）
    - 观看视频领金币（30秒~25分钟）
    - 搜狗输入法 下载体验（需要下载安装）

用法：
  python miui_browser.py scan      扫描任务列表
  python miui_browser.py run       执行可自动的任务
"""
import subprocess, sys, os, re, time, random

ADB = r"D:\software\scrcpy\adb.exe"
WORK = r"D:\software\scrcpy\_auto"
os.makedirs(WORK, exist_ok=True)

# 可自动的任务关键词 → 操作类型
AUTO_TASKS = {
    "浏览": "browse",         # 浏览类：点按钮 → 停留 → 返回
    "打卡": "checkin",        # 点去打卡
    "体验": "visit",          # 体验类：点按钮 → 停留 → 返回
}

# 跳过的任务关键词（看视频太久 / 需要下载）
# 只跳过「看视频」类任务（用户明确要求跳过看视频太久的）
# 浏览类（15秒/30秒）不跳过，属于「打开就行」
SKIP_KEYWORDS = (
    "看短视频", "观看视频", "看视频",
    "下载并体验",
)

BROWSE_WAIT = 18   # 浏览 15 秒任务的停留时间（留 3 秒余量）
VISIT_WAIT = 15   # 体验应用的停留时间


def sh(cmd, timeout=45):
    return subprocess.run([ADB, "shell", cmd], capture_output=True, text=True,
                          timeout=timeout, encoding="utf-8", errors="replace")


def log(msg):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, flush=True)


def dump_nodes(retries=2):
    """抓元素树。失败返回空列表。"""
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


def tap(x, y, jitter=5):
    jx = random.randint(-jitter, jitter)
    jy = random.randint(-jitter, jitter)
    sh("input tap %d %d" % (int(x) + jx, int(y) + jy))


def swipe(y1, y2, dur=300):
    sh("input swipe %d %d %d %d %d" % (540, y1, 540, y2, dur))


def is_browser_task_center():
    pkg, act = foreground()
    return "browser" in (pkg or "") and "TaskCenter" in (act or "")


def back_to_task_center(max_tries=4):
    """确保回到任务中心页面。"""
    for i in range(max_tries):
        if is_browser_task_center():
            nodes = dump_nodes()
            has = any("任务中心" in (n['t'] or '') for n in nodes)
            if has:
                return True
        pkg, act = foreground()
        if "browser" not in (pkg or ""):
            # 在外部 App，按返回
            sh("input keyevent KEYCODE_BACK")
            time.sleep(2)
            continue
        # 在浏览器但不在任务中心，按返回
        sh("input keyevent KEYCODE_BACK")
        time.sleep(2)
    return False


def parse_tasks(nodes):
    """解析任务列表，返回 [{name, action, cx, cy, skip}]。"""
    tasks = []
    for n in nodes:
        t = n['t']
        if not t:
            continue
        # 找按钮
        if not n['clk']:
            continue
        if t in ("去浏览", "去体验", "去打卡", "去赚钱", "去提现",
                 "下载", "去观看", "去打开", "待打开"):
            # 找任务名：同一行（y 相近）、在按钮左侧的长文本
            name = ""
            best_len = 0
            for m in nodes:
                if abs(m['cy'] - n['cy']) > 80:
                    continue
                if m['cx'] > n['cx']:
                    continue
                t = m['t']
                if not t or len(t) < 5:
                    continue
                if re.match(r'^(最高|版本|coin|¥)', t):
                    continue
                if t.strip().isdigit():
                    continue
                if len(t) > best_len:
                    best_len = len(t)
                    name = t
            # 如果同行没找到，扩大范围找上方文本
            if not name:
                for m in nodes:
                    if m['cy'] < n['cy'] and 0 < n['cy'] - m['cy'] < 150:
                        t = m['t']
                        if not t or len(t) < 5:
                            continue
                        if re.match(r'^(最高|版本|coin)', t):
                            continue
                        if t.strip().isdigit():
                            continue
                        if len(t) > best_len:
                            best_len = len(t)
                            name = t
            # 判断操作类型
            action = "unknown"
            for kw, act in AUTO_TASKS.items():
                if kw in name:
                    action = act
                    break
            # 「待打开」按钮也归为体验类
            if action == 'unknown' and t == '待打开':
                action = 'visit'
            # 判断是否跳过：按钮是下载/去观看的直接跳过
            skip = any(k in name for k in SKIP_KEYWORDS) or t in ("下载", "去观看")
            tasks.append({
                "name": name, "btn": t, "action": action,
                "cx": n['cx'], "cy": n['cy'], "skip": skip,
            })
    return tasks


def cmd_scan():
    nodes = dump_nodes()
    if not nodes:
        log("抓不到元素树，检查是否在任务中心")
        return
    tasks = parse_tasks(nodes)
    pkg, act = foreground()
    print("pkg=%s" % pkg)
    print("任务数: %d" % len(tasks))
    for t in tasks:
        mark = "✗跳过" if t['skip'] else "✓做 "
        print(f"  {mark} {t['name'][:30]!r} btn={t['btn']!r} {t['action']}")


def get_coins():
    """抓取当前金币余额。返回数字，抓不到返回 None。"""
    nodes = dump_nodes()
    for n in nodes:
        t = n["t"] or ""
        m = re.search(r"金币收益\s*(\d+)", t)
        if m:
            return int(m.group(1))
    return None


def snapshot_task(t):
    """记录任务当前按钮文字。"""
    if t.get("btn"):
        return t["btn"]
    nodes = dump_nodes()
    for n in nodes:
        if n["clk"] and abs(n["cy"] - t["cy"]) < 80 and abs(n["cx"] - t["cx"]) < 100:
            return n["t"] or n.get("d") or ""
    return ""


def verify_success(t, old_btn, old_coins=None):
    """完成后验证：金币增加 或 按钮变化 = 成功。"""
    time.sleep(2)
    # 金币检测
    if old_coins is not None:
        new_coins = get_coins()
        if new_coins is not None and new_coins > old_coins:
            log("  金币增加: %d -> %d (+%d)" % (old_coins, new_coins, new_coins - old_coins))
            return True
        if new_coins is not None:
            log("  金币未变: %d -> %d" % (old_coins, new_coins))
    # 按钮检测
    if not old_btn:
        log("  无法验证（未记录按钮初始状态）")
        return False
    nodes = dump_nodes()
    for n in nodes:
        if n["clk"] and abs(n["cy"] - t["cy"]) < 120 and abs(n["cx"] - t["cx"]) < 120:
            new_btn = n["t"] or n.get("d") or ""
            if new_btn != old_btn:
                log("  按钮变化: [%s] -> [%s]" % (old_btn, new_btn))
                return True
            else:
                log("  按钮未变: [%s]，未完成" % old_btn)
                return False
    log("  按钮已消失，视为完成")
    return True


def return_to_task_center():
    """返回任务中心。"""
    for _ in range(5):
        pkg, act = foreground()
        if "browser" in (pkg or "") and "TaskCenter" in (act or ""):
            nodes = dump_nodes()
            if any("任务中心" in (n["t"] or "") for n in nodes):
                return True
        sh("input keyevent KEYCODE_BACK")
        time.sleep(2)
    return False


def run_browse_task(t):
    """浏览任务：点按钮 -> 停留 -> 返回 -> 验证（金币+按钮）。"""
    old_btn = snapshot_task(t)
    old_coins = get_coins()
    log("  点 [%s] @(%d,%d)" % (t["btn"], t["cx"], t["cy"]))
    tap(t["cx"], t["cy"])
    time.sleep(3)
    log("  停留 %d 秒（浏览）" % BROWSE_WAIT)
    time.sleep(BROWSE_WAIT)
    return_to_task_center()
    ok = verify_success(t, old_btn, old_coins)
    log("  %s 浏览任务%s" % ("OK" if ok else "FAIL", "完成" if ok else "未完成"))
    return ok


def run_checkin_task(t):
    """打卡任务：点按钮 -> 验证。"""
    old_btn = snapshot_task(t)
    old_coins = get_coins()
    log("  点 [%s] @(%d,%d)" % (t["btn"], t["cx"], t["cy"]))
    tap(t["cx"], t["cy"])
    time.sleep(3)
    nodes = dump_nodes()
    for n in nodes:
        if n["clk"] and n["t"] in ("我知道了", "确定", "知道了", "好的"):
            tap(n["cx"], n["cy"])
            time.sleep(1)
            break
    ok = verify_success(t, old_btn, old_coins)
    log("  %s 打卡任务%s" % ("OK" if ok else "FAIL", "完成" if ok else "未完成"))
    return ok


def run_visit_task(t):
    """体验任务：点按钮 -> 停留 -> 返回 -> 验证（金币+按钮）。"""
    old_btn = snapshot_task(t)
    old_coins = get_coins()
    log("  点 [%s] @(%d,%d)" % (t["btn"], t["cx"], t["cy"]))
    tap(t["cx"], t["cy"])
    time.sleep(5)
    log("  停留 %d 秒（体验）" % VISIT_WAIT)
    time.sleep(VISIT_WAIT)
    return_to_task_center()
    ok = verify_success(t, old_btn, old_coins)
    log("  %s 体验任务%s" % ("OK" if ok else "FAIL", "完成" if ok else "未完成"))
    return ok


def cmd_run():
    if not is_browser_task_center():
        log("不在任务中心，请先打开")
        return
    nodes = dump_nodes()
    tasks = parse_tasks(nodes)
    log("找到 %d 个任务" % len(tasks))
    done, failed = 0, 0
    for t in tasks:
        if t["skip"]:
            log("  SKIP [%s]" % t["name"][:20])
            continue
        if t["action"] == "unknown":
            log("  ? 未知操作 [%s]，跳过" % t["name"][:20])
            continue
        log("第 %d 个: [%s]" % (done + failed + 1, t["name"][:24]))
        if t["action"] == "browse":
            ok = run_browse_task(t)
        elif t["action"] == "checkin":
            ok = run_checkin_task(t)
        elif t["action"] == "visit":
            ok = run_visit_task(t)
        else:
            ok = False
        if ok:
            done += 1
        else:
            failed += 1
        time.sleep(random.uniform(3, 6))
    log("=== 成功 %d 个，失败 %d 个 ===" % (done, failed))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "scan"
    if cmd == "scan":
        cmd_scan()
    elif cmd == "run":
        cmd_run()
    else:
        print("命令: scan | run")
