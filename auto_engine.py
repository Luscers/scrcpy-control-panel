# -*- coding: utf-8 -*-
"""自动化工具箱：把「看屏幕 → 决策 → 点击」的底层操作做成紧凑 CLI。

设计目标：给上层（多模态模型）用，每步输出尽量短，省 token。
  - 优先用 uiautomator 元素树：文字和坐标都精确，不用模型估像素
  - 元素树无文字时（自绘界面）退回截图 + 视觉判断
  - 所有命令输出单行或紧凑 JSON，便于快速决策

用法：
  python auto_engine.py state            当前前台 + 关键元素（紧凑）
  python auto_engine.py shot             截图存文件，打印路径
  python auto_engine.py find 关键字      按文字找元素
  python auto_engine.py tap X Y          点击
  python auto_engine.py swipe Y1 Y2      竖向滑动
  python auto_engine.py back             返回键
  python auto_engine.py wait 秒          等待
  python auto_engine.py changed 指纹 秒  等到屏幕变化或超时
"""
import subprocess, sys, os, hashlib, re, json, time

ADB = r"D:\software\scrcpy\adb.exe"
WORK = r"D:\software\scrcpy\_auto"
os.makedirs(WORK, exist_ok=True)


def sh(cmd, timeout=40):
    return subprocess.run([ADB, "shell", cmd], capture_output=True, text=True,
                          timeout=timeout, encoding="utf-8", errors="replace")


def device_size():
    r = sh("wm size")
    m = re.search(r"(\d+)\s*x\s*(\d+)", r.stdout or "")
    return (int(m.group(1)), int(m.group(2))) if m else (1080, 2400)


def shot(max_width=640, quality=80):
    """截图并压缩。返回 (路径, (w,h), 指纹)。"""
    remote = "/sdcard/_e.png"
    png = os.path.join(WORK, "_e.png")
    jpg = os.path.join(WORK, "_e.jpg")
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
    if w > max_width:
        im = im.resize((max_width, int(h * max_width / w)), Image.LANCZOS)
    im.save(jpg, quality=quality)
    with open(jpg, "rb") as f:
        fp = hashlib.md5(f.read()).hexdigest()[:10]
    return jpg, im.size, fp


def dump_nodes(retries=2):
    """抓元素树。返回 [{t,cx,cy,w,h,clk}]，只用短键省空间。

    两个坑（都实际踩过）：
      1. dump 前必须删掉远端旧文件。uiautomator 失败时不会覆盖旧文件，
         直接 pull 会拿到上次甚至几天前的残留，误以为页面没变。
      2. 页面有持续动画时 uiautomator 会报 "could not get idle state"，
         此时抓不到元素树，只能退回截图 + 视觉判断。
    返回空列表表示这次抓不到，调用方应改看截图。
    """
    remote = "/sdcard/_e.xml"
    local = os.path.join(WORK, "_e.xml")
    for attempt in range(retries):
        # 关键：先删远端旧文件，否则可能拉到残留
        sh("rm -f %s" % remote)
        if os.path.exists(local):
            try:
                os.remove(local)
            except Exception:
                pass
        r = sh("uiautomator dump %s" % remote, timeout=45)
        out = (r.stdout or "") + (r.stderr or "")
        if "dumped to" not in out:
            # 抓不到（动画中/空闲状态拿不到），重试一次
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
        if x2 <= x1 or y2 <= y1 or (x2 - x1) < 8 or (y2 - y1) < 8:
            continue
        tm = re.search(r'text="([^"]*)"', a)
        t = (tm.group(1) if tm else "").strip()
        clk = 'clickable="true"' in a
        key = (t, x1, y1, x2, y2)
        if key in seen:
            continue
        seen.add(key)
        out.append({"t": t, "cx": (x1 + x2) // 2, "cy": (y1 + y2) // 2,
                    "w": x2 - x1, "h": y2 - y1, "clk": clk})
    return out


def foreground():
    r = sh("dumpsys activity activities | grep -m1 topResumedActivity")
    line = (r.stdout or "").strip()
    m = re.search(r"(com\.[\w.]+)/([\w.$]+)", line)
    return (m.group(1), m.group(2)) if m else ("?", "?")


def fmt_nodes(nodes, keywords=None, limit=25):
    """紧凑输出：只打有文字的节点。"""
    rows = []
    for n in nodes:
        t = n["t"]
        if not t:
            continue
        if keywords and not any(k in t for k in keywords):
            continue
        rows.append(n)
        if len(rows) >= limit:
            break
    return rows


def cmd_state(args):
    pkg, act = foreground()
    jpg, size, fp = shot()
    nodes = dump_nodes()
    named = fmt_nodes(nodes)
    print("pkg=%s act=%s" % (pkg, act.split(".")[-1]))
    if not nodes:
        print("shot=%s fp=%s nodes=0  <<元素树抓不到（页面有动画），只能看图>>" % (jpg, fp))
    else:
        print("shot=%s fp=%s nodes=%d named=%d" % (jpg, fp, len(nodes), len(named)))
    for n in named:
        print("  %r (%d,%d) %dx%d%s" % (n["t"][:24], n["cx"], n["cy"],
                                        n["w"], n["h"], " *" if n["clk"] else ""))


def cmd_shot(args):
    jpg, size, fp = shot()
    print("%s %s fp=%s" % (jpg, size, fp))


def cmd_find(args):
    if not args:
        print("用法: find 关键字 [关键字2 ...]")
        return
    nodes = dump_nodes()
    hits = [n for n in nodes if n["t"] and any(k in n["t"] for k in args)]
    if not hits:
        print("未找到。有文字的节点共 %d 个：" % len([n for n in nodes if n["t"]]))
        for n in fmt_nodes(nodes, limit=20):
            print("  %r (%d,%d)%s" % (n["t"][:24], n["cx"], n["cy"],
                                      " *" if n["clk"] else ""))
        return
    for n in hits:
        print("%r (%d,%d) %dx%d%s" % (n["t"][:30], n["cx"], n["cy"],
                                      n["w"], n["h"], " *" if n["clk"] else ""))


def cmd_tap(args):
    x, y = int(args[0]), int(args[1])
    sh("input tap %d %d" % (x, y))
    print("tapped %d,%d" % (x, y))


def cmd_swipe(args):
    y1, y2 = int(args[0]), int(args[1])
    dur = int(args[2]) if len(args) > 2 else 300
    w, h = device_size()
    sh("input swipe %d %d %d %d %d" % (w // 2, y1, w // 2, y2, dur))
    print("swiped %d->%d %dms" % (y1, y2, dur))


def cmd_back(args):
    sh("input keyevent KEYCODE_BACK")
    print("back")


def cmd_wait(args):
    t = float(args[0]) if args else 2
    time.sleep(t)
    print("waited %.1fs" % t)


def cmd_changed(args):
    """等到屏幕变化。用法: changed 旧指纹 超时秒"""
    old = args[0] if args else ""
    timeout = float(args[1]) if len(args) > 1 else 15
    t0 = time.time()
    while time.time() - t0 < timeout:
        _, _, fp = shot(max_width=200, quality=40)
        if fp and fp != old:
            print("changed after %.1fs fp=%s" % (time.time() - t0, fp))
            return
        time.sleep(1)
    print("timeout %.0fs unchanged fp=%s" % (timeout, old))


CMDS = {"state": cmd_state, "shot": cmd_shot, "find": cmd_find,
        "tap": cmd_tap, "swipe": cmd_swipe, "back": cmd_back,
        "wait": cmd_wait, "changed": cmd_changed}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in CMDS:
        print("命令: " + " ".join(CMDS))
        sys.exit(1)
    CMDS[sys.argv[1]](sys.argv[2:])
