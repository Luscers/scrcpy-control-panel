# -*- coding: utf-8 -*-
"""支付宝果园任务自动化的执行器（规则层）。

分工：
  - 本脚本负责「机械动作」：截图、解析、点击、等待、判断页面是否变化
  - 遇到元素树抓不到、或规则覆盖不到的页面，导出截图 + 上下文，
    交给多模态模型（我）决策，再由脚本执行

为什么这样分：
  - uiautomator 有文字时（任务列表页）又快又准，不需要模型
  - 但小程序页面经常有动画 → dump 失败（could not get idle state）
    → 退回截图 + 视觉判断

用法：
  python auto_task.py status          打印当前状态摘要
  python auto_task.py claim           尝试领取所有可领任务（一轮）
  python auto_task.py run [轮数]      循环执行
"""
import subprocess, sys, os, re, time, json, hashlib

ADB = r"D:\software\scrcpy\adb.exe"
WORK = r"D:\software\scrcpy\_auto"
os.makedirs(WORK, exist_ok=True)
STATE_FILE = os.path.join(WORK, "state.json")
LOG_FILE = os.path.join(WORK, "auto.log")

# 任务列表页的按钮文字 → 动作类型
BTN_CLAIM = ("领取",)                          # 直接点，立即到账
BTN_ACTION = ("去点击", "去完成", "去邀请", "去看看", "去逛逛", "去领取")
BTN_DONE_MARK = ("已领取", "已发放", "已完成", "可领")   # 含「可领」用于 21:00可领


def sh(cmd, timeout=40):
    return subprocess.run([ADB, "shell", cmd], capture_output=True, text=True,
                          timeout=timeout, encoding="utf-8", errors="replace")


def log(msg):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def shot(max_width=640, quality=80, name="_t"):
    remote = "/sdcard/_%s.png" % name
    png = os.path.join(WORK, "%s.png" % name)
    jpg = os.path.join(WORK, "%s.jpg" % name)
    sh("screencap -p %s" % remote)
    subprocess.run([ADB, "pull", remote, png], capture_output=True, timeout=30)
    sh("rm -f %s" % remote)
    if not os.path.exists(png):
        return None, None, None
    try:
        from PIL import Image
        im = Image.open(png).convert("RGB")
    except Exception:
        return None, None, None
    w, h = im.size
    orig = (w, h)
    if w > max_width:
        im = im.resize((max_width, int(h * max_width / w)), Image.LANCZOS)
    im.save(jpg, quality=quality)
    with open(jpg, "rb") as f:
        fp = hashlib.md5(f.read()).hexdigest()[:10]
    return jpg, orig, fp


def dump_nodes(retries=2):
    """抓元素树。失败（动画中）返回空列表。"""
    remote = "/sdcard/_t.xml"
    local = os.path.join(WORK, "_t.xml")
    for attempt in range(retries):
        sh("rm -f %s" % remote)
        if os.path.exists(local):
            try:
                os.remove(local)
            except Exception:
                pass
        r = sh("uiautomator dump %s" % remote, timeout=45)
        if "dumped to" not in (r.stdout or "") + (r.stderr or ""):
            if attempt + 1 < retries:
                time.sleep(0.6)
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
        k = (t, x1, y1)
        if k in seen:
            continue
        seen.add(k)
        out.append({"t": t, "cx": (x1 + x2) // 2, "cy": (y1 + y2) // 2,
                    "w": x2 - x1, "h": y2 - y1,
                    "clk": 'clickable="true"' in a})
    return out


def foreground():
    r = sh("dumpsys activity activities | grep -m1 topResumedActivity")
    m = re.search(r"(com\.[\w.]+)/([\w.$]+)", (r.stdout or ""))
    return (m.group(1), m.group(2)) if m else ("?", "?")


def tap(x, y, jitter=8):
    """点击。默认加 ±8px 随机偏移。

    真人不会每次都点按钮正中心，固定坐标是很容易被识别的机器特征。
    """
    import random
    jx = random.randint(-jitter, jitter) if jitter > 0 else 0
    jy = random.randint(-jitter, jitter) if jitter > 0 else 0
    sh("input tap %d %d" % (int(x) + jx, int(y) + jy))


def find_buttons(nodes):
    """从元素树里找出任务按钮：返回 [{text, cx, cy, kind}]。

    kind: 'claim'（可直接领）/ 'action'（需要跳转完成）/ 'done'（已完成）
    """
    out = []
    for n in nodes:
        t = n["t"]
        if not t:
            continue
        kind = None
        if any(k in t for k in BTN_CLAIM) and not any(d in t for d in BTN_DONE_MARK):
            kind = "claim"
        elif any(k in t for k in BTN_ACTION):
            kind = "action"
        elif any(d in t for d in BTN_DONE_MARK):
            kind = "done"
        if kind:
            # 只保留像按钮的（窄而扁）
            out.append({"text": t, "cx": n["cx"], "cy": n["cy"], "kind": kind,
                        "w": n["w"], "h": n["h"]})
    return out


def cmd_status():
    jpg, orig, fp = shot()
    pkg, act = foreground()
    nodes = dump_nodes()
    print("pkg=%s" % pkg)
    print("act=%s" % act.split(".")[-1])
    print("shot=%s fp=%s" % (jpg, fp))
    if not nodes:
        print("nodes=0  <<元素树抓不到，需要看图>>")
        return
    btns = find_buttons(nodes)
    print("nodes=%d buttons=%d" % (len(nodes), len(btns)))
    for b in btns:
        print("  [%s] %r (%d,%d)" % (b["kind"], b["text"][:20], b["cx"], b["cy"]))


def cmd_claim():
    """领取一轮：点所有 claim 按钮，逐个确认。"""
    jpg, orig, fp = shot()
    pkg, act = foreground()
    nodes = dump_nodes()
    if not nodes:
        log("元素树抓不到，需要人工/模型看图决策 → %s" % jpg)
        return
    btns = find_buttons(nodes)
    claims = [b for b in btns if b["kind"] == "claim"]
    log("页面 %s | 按钮 %d 个，可领 %d 个" % (act.split(".")[-1], len(btns), len(claims)))
    if not claims:
        log("没有可直接领取的任务")
        return
    for b in claims:
        log("  点「%s」@(%d,%d)" % (b["text"][:14], b["cx"], b["cy"]))
        tap(b["cx"], b["cy"])
        time.sleep(1.5)
        # 点完再抓一次，确认状态变了
        _, _, fp2 = shot(max_width=200, quality=40, name="_chk")
        if fp2 and fp2 != fp:
            log("    ✓ 页面已变化")
            fp = fp2
        else:
            log("    ? 页面未变化，可能没点到或被弹窗挡住")
        time.sleep(1.0)


def cmd_run(args):
    rounds = int(args[0]) if args else 5
    interval = float(args[1]) if len(args) > 1 else 8
    log("=== 开始自动领取，%d 轮，间隔 %.0fs ===" % (rounds, interval))
    for i in range(rounds):
        log("--- 第 %d/%d 轮 ---" % (i + 1, rounds))
        pkg, act = foreground()
        if "Alipay" not in (pkg or ""):
            log("前台不是支付宝（%s），停止" % pkg)
            break
        cmd_claim()
        if i + 1 < rounds:
            time.sleep(interval)
    log("=== 结束 ===")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    args = sys.argv[2:]
    if cmd == "status":
        cmd_status()
    elif cmd == "claim":
        cmd_claim()
    elif cmd == "run":
        cmd_run(args)
    else:
        print("命令: status | claim | run [轮数] [间隔秒]")
