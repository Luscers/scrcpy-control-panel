# -*- coding: utf-8 -*-
"""自定义点击顺序 —— 可视化取点 + 序列回放

两条命令：
  record  <名字>   截图弹窗，在图上按顺序点选，自动生成序列
  run     <名字>   按保存的顺序执行

为什么不做「录制真人操作」：读 /dev/input 需要 root，零售版系统拿不到。
所以改成「截图取点」——效果一样，而且更可控。

序列存在 click_sequences.json，格式见文件内注释。

步骤类型：
  tap       点击固定坐标（默认 ±6px 随机偏移）
  tap_text  按文字/content-desc 找元素再点（比硬编码坐标耐用）
  wait      等待 N 秒
  swipe     滑动
  back      返回键
  if_text   有某文字才执行 then，否则执行 else
  repeat    重复一组步骤
"""
import subprocess, sys, os, re, json, time, random

ADB = r"D:\software\scrcpy\adb.exe"
WORK = r"D:\software\scrcpy\_auto"
os.makedirs(WORK, exist_ok=True)
SEQ_FILE = r"D:\software\scrcpy\click_sequences.json"


# ------------------------------------------------------------------ 基础
def sh(cmd, timeout=45):
    return subprocess.run([ADB, "shell", cmd], capture_output=True, text=True,
                          timeout=timeout, encoding="utf-8", errors="replace")


def device_size():
    r = sh("wm size")
    m = re.search(r"(\d+)\s*x\s*(\d+)", r.stdout or "")
    return (int(m.group(1)), int(m.group(2))) if m else (1080, 2400)


def screenshot():
    """截整屏 PNG，返回本地路径。"""
    remote = "/sdcard/_cs.png"
    local = os.path.join(WORK, "_cs.png")
    sh("screencap -p %s" % remote)
    subprocess.run([ADB, "pull", remote, local], capture_output=True, timeout=30)
    sh("rm -f %s" % remote)
    return local if os.path.exists(local) else None


# dump 结果缓存：1.5 秒内复用。
# 一个序列里常有连续的 tap_text / if_text，每次都 dump 要 3.5 秒
# （失败还要重试，7 秒），累积极慢。1.5 秒内的结果认为仍然有效。
_dump_cache = {"t": 0.0, "nodes": None}

DUMP_CACHE_TTL = 1.5


def dump_nodes(retries=2, use_cache=True):
    """抓元素树，返回 [{t,d,cx,cy,w,h,clk}]。失败返回空列表。

    use_cache=True 时，1.5 秒内的结果直接复用。
    需要确保看到最新页面时（如刚点完按钮）传 use_cache=False。
    """
    now = time.time()
    if use_cache and _dump_cache["nodes"] is not None \
            and now - _dump_cache["t"] < DUMP_CACHE_TTL:
        return _dump_cache["nodes"]
    remote = "/sdcard/_cs.xml"
    local = os.path.join(WORK, "_cs.xml")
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
        _dump_cache["t"] = time.time()
        _dump_cache["nodes"] = []
        return []
    try:
        with open(local, encoding="utf-8", errors="replace") as f:
            s = f.read()
    except Exception:
        _dump_cache["t"] = time.time()
        _dump_cache["nodes"] = []
        return []
    out, seen = [], set()
    for m in re.finditer(r"<node([^>]*)>", a_src := s):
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
    _dump_cache["t"] = time.time()
    _dump_cache["nodes"] = out
    return out


def tap(x, y, jitter=6):
    """点击。点完清空 dump 缓存——页面可能已经变了。"""
    jx = random.randint(-jitter, jitter) if jitter > 0 else 0
    jy = random.randint(-jitter, jitter) if jitter > 0 else 0
    sh("input tap %d %d" % (int(x) + jx, int(y) + jy))
    _dump_cache["nodes"] = None


def swipe(x1, y1, x2, y2, dur=300):
    sh("input swipe %d %d %d %d %d" % (x1, y1, x2, y2, dur))


# ------------------------------------------------------------------ 序列读写
def load_seqs():
    if os.path.exists(SEQ_FILE):
        try:
            with open(SEQ_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print("读取序列文件失败:", e)
    return {"sequences": {}}


def save_seqs(data):
    with open(SEQ_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ------------------------------------------------------------------ 执行
def find_by_text(keyword, nodes=None):
    """按 text 或 content-desc 找第一个匹配的可点元素。"""
    if nodes is None:
        nodes = dump_nodes()
    # 优先可点的
    for pass_clk in (True, False):
        for n in nodes:
            if pass_clk and not n["clk"]:
                continue
            if keyword in n["t"] or keyword in n["d"]:
                return n
    return None


def run_steps(steps, depth=0, seq_name=""):
    """执行一组步骤。depth 用于里层日志缩进。"""
    pre = "  " * depth
    for i, st in enumerate(steps, 1):
        typ = st.get("type")
        note = st.get("note", "")
        label = ("%s[%d] %s %s" % (pre, i, typ, note)).rstrip()
        try:
            if typ == "tap":
                print(label + "  @(%d,%d)" % (st["x"], st["y"]), flush=True)
                tap(st["x"], st["y"], st.get("jitter", 6))
            elif typ == "tap_text":
                kw = st["keyword"]
                n = find_by_text(kw)
                if n:
                    print(label + "  找到「%s」@(%d,%d)"
                          % (n["t"] or n["d"], n["cx"], n["cy"]), flush=True)
                    tap(n["cx"], n["cy"], st.get("jitter", 6))
                else:
                    # 降级：元素树抓不到时（自绘页面/视频页），用备用坐标
                    fb = st.get("fallback")
                    if fb and "x" in fb and "y" in fb:
                        print(label + "  ⚠️ 抓不到元素，用备用坐标 (%d,%d)"
                              % (fb["x"], fb["y"]), flush=True)
                        tap(fb["x"], fb["y"], st.get("jitter", 6))
                    else:
                        print(label + "  ⚠️ 没找到「%s」且无备用坐标，跳过" % kw,
                              flush=True)
                        if st.get("abort_if_missing"):
                            print(pre + "  → 标记为必须，中止", flush=True)
                            return False
            elif typ == "wait":
                sec = float(st.get("sec", 1))
                print(label + "  等 %.1fs" % sec, flush=True)
                time.sleep(sec)
            elif typ == "swipe":
                print(label, flush=True)
                swipe(int(st["x1"]), int(st["y1"]), int(st["x2"]),
                      int(st["y2"]), int(st.get("dur", 300)))
            elif typ == "back":
                print(label, flush=True)
                sh("input keyevent KEYCODE_BACK")
            elif typ == "if_text":
                kw = st["keyword"]
                n = find_by_text(kw)
                branch = "then" if n else "else"
                print(label + "  「%s」%s → 走 %s"
                      % (kw, "存在" if n else "不存在", branch), flush=True)
                sub = st.get(branch) or []
                if sub and not run_steps(sub, depth + 1, seq_name):
                    return False
            elif typ == "repeat":
                times = int(st.get("times", 1))
                print(label + "  ×%d" % times, flush=True)
                sub = st.get("steps") or []
                for k in range(times):
                    print("%s  --- 第 %d/%d 次 ---" % (pre, k + 1, times), flush=True)
                    if not run_steps(sub, depth + 1, seq_name):
                        return False
            else:
                print(label + "  ⚠️ 未知步骤类型，跳过", flush=True)
        except Exception as e:
            print(label + "  ❌ 出错: %s" % e, flush=True)
            return False
    return True


def cmd_run(args):
    if not args:
        print("用法: run <序列名>")
        return
    name = args[0]
    data = load_seqs()
    seq = data.get("sequences", {}).get(name)
    if not seq:
        print("找不到序列「%s」。已有: %s"
              % (name, list(data.get("sequences", {}).keys())))
        return
    print("=== 执行序列「%s」 ===" % name, flush=True)
    if seq.get("description"):
        print("  说明: %s" % seq["description"], flush=True)
    t0 = time.time()
    ok = run_steps(seq.get("steps") or [])
    print("=== %s，用时 %.1fs ===" % ("完成" if ok else "中断", time.time() - t0),
          flush=True)


def cmd_list(args):
    data = load_seqs()
    seqs = data.get("sequences", {})
    if not seqs:
        print("还没有任何序列。用 record 创建：")
        print("  python click_seq.py record 我的序列")
        return
    print("共 %d 个序列:" % len(seqs))
    for name, seq in seqs.items():
        steps = seq.get("steps") or []
        print("  %-20s %d 步  %s" % (name, len(steps), seq.get("description", "")))


def cmd_show(args):
    if not args:
        print("用法: show <序列名>")
        return
    data = load_seqs()
    seq = data.get("sequences", {}).get(args[0])
    if not seq:
        print("找不到序列「%s」" % args[0])
        return
    print(json.dumps(seq, ensure_ascii=False, indent=2))


# ------------------------------------------------------------------ 可视化取点
def cmd_record(args):
    if not args:
        print("用法: record <序列名> [说明]")
        return
    name = args[0]
    desc = args[1] if len(args) > 1 else ""

    png = screenshot()
    if not png:
        print("截图失败，检查手机是否连接")
        return

    import tkinter as tk
    from PIL import Image, ImageDraw, ImageTk

    dev_w, dev_h = device_size()
    img = Image.open(png).convert("RGB")

    # 缩放到适合屏幕显示
    max_h = 900
    scale = min(1.0, max_h / img.height)
    view_w = int(img.width * scale)
    view_h = int(img.height * scale)
    view = img.resize((view_w, view_h), Image.LANCZOS)

    steps = []
    markers = []

    root = tk.Tk()
    root.title("取点 - %s" % name)
    canvas = tk.Canvas(root, width=view_w, height=view_h, highlightthickness=0)
    canvas.pack()

    photo = ImageTk.PhotoImage(view)
    canvas.create_image(0, 0, anchor="nw", image=photo)

    hint = tk.Label(root, text="", font=("Microsoft YaHei UI", 9), anchor="w",
                    justify="left")
    hint.pack(fill="x")

    state = {"wait_after": 1.0}

    def redraw():
        canvas.delete("mark")
        for idx, (sx, sy, step) in enumerate(markers, 1):
            r = 11
            canvas.create_oval(sx - r, sy - r, sx + r, sy + r,
                               outline="#007aff", width=2, tags="mark")
            canvas.create_text(sx, sy, text=str(idx), fill="#007aff",
                               font=("Microsoft YaHei UI", 9, "bold"), tags="mark")
        # 连线表示顺序
        for i in range(1, len(markers)):
            canvas.create_line(markers[i - 1][0], markers[i - 1][1],
                               markers[i][0], markers[i][1],
                               fill="#007aff", width=1, dash=(3, 3), tags="mark")
        update_hint()

    def update_hint():
        txt = "已记录 %d 步 | 每次点击后自动等待 %.1fs" % (len(markers), state["wait_after"])
        txt += "\n点击画面添加点 · 右键撤销 · 滚轮调等待时长 · 回车保存 · Esc 取消"
        hint.config(text=txt)

    def on_click(e):
        dx = int(e.x / scale)
        dy = int(e.y / scale)
        dx = max(0, min(dev_w - 1, dx))
        dy = max(0, min(dev_h - 1, dy))
        step = {"type": "tap", "x": dx, "y": dy}
        if state["wait_after"] > 0:
            markers.append((e.x, e.y, step))
            steps.append(step)
            steps.append({"type": "wait", "sec": round(state["wait_after"], 1)})
        else:
            markers.append((e.x, e.y, step))
            steps.append(step)
        redraw()

    def on_right(e):
        if markers:
            markers.pop()
            # 同步删掉 steps 里对应的 tap(+wait)
            if steps and steps[-1].get("type") == "wait":
                steps.pop()
            if steps and steps[-1].get("type") == "tap":
                steps.pop()
            redraw()

    def on_wheel(e):
        delta = -0.5 if e.delta > 0 else 0.5
        state["wait_after"] = max(0.0, min(30.0, state["wait_after"] + delta))
        update_hint()

    def on_save(e=None):
        if not steps:
            hint.config(text="还没记录任何点")
            return
        data = load_seqs()
        data.setdefault("sequences", {})[name] = {
            "description": desc,
            "device": [dev_w, dev_h],
            "steps": steps,
        }
        save_seqs(data)
        print("已保存序列「%s」，共 %d 步 → %s" % (name, len(steps), SEQ_FILE))
        root.destroy()

    def on_cancel(e=None):
        print("已取消，未保存")
        root.destroy()

    canvas.bind("<Button-1>", on_click)
    canvas.bind("<Button-3>", on_right)
    canvas.bind("<MouseWheel>", on_wheel)
    root.bind("<Return>", on_save)
    root.bind("<Escape>", on_cancel)

    redraw()
    root.mainloop()


# ------------------------------------------------------------------ 入口
if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        print("命令: record <名字> [说明] | run <名字> | list | show <名字>")
        sys.exit(1)
    cmd = sys.argv[1]
    args = sys.argv[2:]
    if cmd == "record":
        cmd_record(args)
    elif cmd == "run":
        cmd_run(args)
    elif cmd == "list":
        cmd_list(args)
    elif cmd == "show":
        cmd_show(args)
    else:
        print("未知命令:", cmd)
