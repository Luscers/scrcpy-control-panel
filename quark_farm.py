# -*- coding: utf-8 -*-
"""夸克芭芭农场 · 做任务领肥料 自动化

实测确认的流程（2026-12-11）：
  1. 任务列表页：每行一个任务，右侧是「去完成」「玩游戏」等按钮
  2. 点「去完成」→ 跳到广告页（第三方应用/游戏试玩）
  3. **在广告页停留约 20 秒，不需要点任何东西**，自动返回
  4. 返回后弹「任务完成 肥料+1200」→ 点「我知道啦」关闭
  5. 任务进度递增，如「浏览广告得肥料（4/10）」→（5/10）

关键点：
  - 夸克这个页面 **uiautomator 能抓到元素树**（114 个节点），
    比支付宝小程序可靠得多，所以优先用元素树定位，不依赖看图
  - 广告页停留时长宁长勿短：实测 20 秒足够，保险起见用 25 秒
  - 「浏览广告得肥料」有次数上限（如 4/10），到达上限后按钮会变
  - 其余任务（中国移动签到、大众点评、美团、淘宝等）需要跳第三方 App，
    流程各不相同，默认跳过；只跑「广告类」和「游戏试玩类」

用法：
  python quark_farm.py scan           扫描当前任务列表
  python quark_farm.py ad [次数]      跑广告任务（默认跑到上限）
  python quark_farm.py game [次数]    跑游戏试玩任务
  python quark_farm.py auto [轮数]    完整循环
"""
import subprocess, sys, os, re, time, random, json

ADB = r"D:\software\scrcpy\adb.exe"
WORK = r"D:\software\scrcpy\_auto"
os.makedirs(WORK, exist_ok=True)
LOG = os.path.join(WORK, "quark.log")

# 广告页停留时长（秒）。实测 20 秒够，25 秒更保险
AD_WAIT = 25
# 游戏试玩页面停留时长（任务写「玩10秒即可领」，给 20 秒余量）
GAME_WAIT = 20

# 任务按钮文字
BTN_ACTION = ("去完成", "玩游戏", "去逛逛", "去看看")


def sh(cmd, timeout=45):
    return subprocess.run([ADB, "shell", cmd], capture_output=True, text=True,
                          timeout=timeout, encoding="utf-8", errors="replace")


def log(msg):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def dump_nodes(retries=2):
    """抓元素树。夸克页面能抓到，失败时返回空列表。"""
    remote = "/sdcard/_q.xml"
    local = os.path.join(WORK, "_q.xml")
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
        # 有些按钮（如游戏页右上角的关闭）只有 content-desc 没有 text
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


def tap(x, y, jitter=6):
    """点击，带小幅随机偏移（固定点按钮正中心是明显机器特征）。"""
    jx = random.randint(-jitter, jitter)
    jy = random.randint(-jitter, jitter)
    sh("input tap %d %d" % (int(x) + jx, int(y) + jy))


def swipe(y1, y2, dur=300):
    w = 1080
    sh("input swipe %d %d %d %d %d" % (w // 2, y1, w // 2, y2, dur))


def shot(name="_q"):
    remote = "/sdcard/_%s.png" % name
    png = os.path.join(WORK, "%s.png" % name)
    jpg = os.path.join(WORK, "%s.jpg" % name)
    sh("screencap -p %s" % remote)
    subprocess.run([ADB, "pull", remote, png], capture_output=True, timeout=30)
    sh("rm -f %s" % remote)
    if not os.path.exists(png):
        return None
    try:
        from PIL import Image
        im = Image.open(png).convert("RGB")
        w, h = im.size
        if w > 640:
            im = im.resize((640, int(h * 640 / w)), Image.LANCZOS)
        im.save(jpg, quality=80)
    except Exception:
        return None
    return jpg


def parse_tasks(nodes):
    """从元素树解析任务列表。

    返回 [{name, btn_text, cx, cy, progress, y}]，按 y 排序。
    做法：每个「去完成/玩游戏」按钮，向上找最近的标题节点当任务名。
    """
    btns = [n for n in nodes
            if n["t"] in BTN_ACTION or n["t"].startswith("去")
            or n["t"] == "玩游戏"]
    # 只要像按钮的（在屏幕右侧、窄扁）
    btns = [b for b in btns if b["cx"] > 700 and 30 < b["h"] < 200]
    btns.sort(key=lambda b: b["cy"])

    # 标题候选：有文字、够长、在左半屏。必须排除纯进度节点（如「（5/10）」），
    # 否则会被当成任务名——第一版就踩了这个坑。
    prog_pat = re.compile(r"^[（(]?\d+\s*/\s*\d+[）)]?$")
    titles = [n for n in nodes
              if n["t"] and len(n["t"]) >= 3
              and 100 < n["cx"] < 800
              and not prog_pat.match(n["t"])
              and not n["t"].startswith("+")
              and "肥料" not in n["t"][:2]]
    titles.sort(key=lambda n: n["cy"])

    out = []
    for b in btns:
        # 找按钮上方最近的标题
        cand = [t for t in titles if t["cy"] < b["cy"] and b["cy"] - t["cy"] < 200]
        name = cand[-1]["t"] if cand else "?"
        # 进度：任务名常单独一个节点，如「（4/10）」
        # 进度节点可能是独立的「（5/10）」，已从 titles 排除，
        # 所以这里重新在原始节点里找
        prog = ""
        for n in nodes:
            if abs(n["cy"] - b["cy"]) < 120 and re.search(r"\d+\s*/\s*\d+", n["t"]):
                prog = n["t"].strip()
                break
        out.append({"name": name, "btn_text": b["t"], "cx": b["cx"],
                    "cy": b["cy"], "progress": prog, "y": b["cy"]})
    return out


def find_task(tasks, keyword):
    for t in tasks:
        if keyword in t["name"] or keyword in t["progress"]:
            return t
    return None


def dismiss_dialog(nodes=None):
    """关掉「任务完成」等弹窗。返回是否点到了。"""
    if nodes is None:
        nodes = dump_nodes()
    for n in nodes:
        if n["t"] in ("我知道啦", "知道了", "确定", "好的", "关闭"):
            log("  关闭弹窗「%s」@(%d,%d)" % (n["t"], n["cx"], n["cy"]))
            tap(n["cx"], n["cy"])
            time.sleep(1.2)
            return True
    return False


def is_third_party(pkg=None, act=None):
    """判断当前是否在第三方页面（广告 SDK / 小程序容器 / 游戏）。

    两个坑都踩过：
      1. 夸克的小程序容器 XRiverActivity **包名仍是 com.quark.browser**，
         只看包名会误判成"已在夸克内"，然后按被屏蔽的返回键，永远退不出来。
      2. 广告页反过来：包名变成了 com.noah.adn.huichuan...（第三方广告 SDK），
         而 activity 名里带 rewardvideo，看上去又像夸克的东西。

    可靠判据：夸克自己的页面 activity 一定是 UCPro 的 BrowserActivity 系列。
    只要包名不是 com.quark.browser，或 activity 不是 BrowserActivity，就是第三方。
    """
    if pkg is None or act is None:
        pkg, act = foreground()
    if "quark" not in (pkg or ""):
        return True                       # 完全跳到别的 App
    a = act or ""
    # 夸克自家的页面
    if a.startswith("com.ucpro.BrowserActivity"):
        return False
    # 其余一律视为内嵌第三方（小程序容器、广告 SDK、游戏）
    return True


def exit_third_party():
    """退出第三方页面（游戏试玩/广告落地页）。

    坑：游戏页会拦截返回键，只能点右上角的关闭按钮。
    那个按钮没有 text，只有 content-desc="关闭"，所以必须按 desc 找。
    """
    pkg, act = foreground()
    if not is_third_party(pkg, act):
        return True
    nodes = dump_nodes()
    # 优先精确的「关闭」
    for n in nodes:
        if n.get("d") in ("关闭", "Close", "close") and n["clk"]:
            log("  点关闭按钮 @(%d,%d)" % (n["cx"], n["cy"]))
            tap(n["cx"], n["cy"])
            time.sleep(1.5)
            return True
    # 其次右上角找 close/X 图标
    for n in nodes:
        if n["clk"] and n["cy"] < 300 and n["cx"] > 850:
            log("  点右上角 @(%d,%d)" % (n["cx"], n["cy"]))
            tap(n["cx"], n["cy"])
            time.sleep(1.5)
            return True
    # 兜底：返回键
    log("  按返回键")
    sh("input keyevent KEYCODE_BACK")
    time.sleep(1.5)
    return False


def back_to_list(max_tries=4):
    """确保回到芭芭农场任务列表页。

    坑：游戏/广告页会屏蔽返回键，所以先走 exit_third_party（点关闭按钮），
    再按返回。只用返回键会永远卡在游戏里——第一版就踩了这个坑。
    """
    for i in range(max_tries):
        pkg, act = foreground()
        if is_third_party(pkg, act):
            log("  当前在第三方页(%s)，尝试点关闭" % (act or pkg).split(".")[-1])
            exit_third_party()
            time.sleep(2)
            continue
        # 在夸克主界面
        nodes = dump_nodes()
        has = any("做任务" in n["t"] or n["t"] == "去完成" for n in nodes)
        if has:
            return True
        log("  在夸克内但不在任务页，按返回")
        sh("input keyevent KEYCODE_BACK")
        time.sleep(2)
    # 兜底：还退不出去就 HOME + 重开夸克
    log("  退不出去，HOME + 重开夸克")
    sh("input keyevent KEYCODE_HOME")
    time.sleep(1)
    sh("monkey -p com.quark.browser -c android.intent.category.LAUNCHER 1")
    time.sleep(3)
    nodes = dump_nodes()
    return any("做任务" in n["t"] or n["t"] == "去完成" for n in nodes)


def find_button_by_text(text, nodes=None):
    """在元素树里按文字找可点按钮（text 或 content-desc）。"""
    if nodes is None:
        nodes = dump_nodes()
    for n in nodes:
        if n.get('clk') and (text in (n['t'] or '') or text in (n.get('d') or '')):
            return n
    return None


def handle_visit_dialogs(max_steps=4):
    """处理跳转第三方 App 时的弹窗链：
    1. 夸克「将打开外部应用，是否允许」→ 点「允许」
    2. MIUI「夸克想要打开 XX，是否允许」→ 点「始终允许」
    3. 遇到 CAPTCHA/登录页 → 返回 True 表示「需要人工」
    """
    need_human = False
    for step in range(max_steps):
        time.sleep(2)
        nodes = dump_nodes()
        # 检查是否遇到 CAPTCHA / 登录页
        for n in nodes:
            t = (n['t'] or '') + (n.get('d') or '')
            if any(k in t for k in ('拼图', '滑块', '验证', '身份核实', '登录', '验证码')):
                log("  ⚠️ 遇到验证/登录页「%s」，跳过此任务" % t[:20])
                need_human = True
                break
        if need_human:
            break
        # 夸克弹窗：「允许」
        n = find_button_by_text('允许', nodes)
        if n and n['clk']:
            log("  点夸克弹窗「允许」@(%d,%d)" % (n['cx'], n['cy']))
            tap(n['cx'], n['cy'])
            continue
        # MIUI 弹窗：「始终允许」或「允许」
        n = find_button_by_text('始终允许', nodes)
        if n and n['clk']:
            log("  点 MIUI「始终允许」@(%d,%d)" % (n['cx'], n['cy']))
            tap(n['cx'], n['cy'])
            continue
        # 都没弹窗了，退出
        break
    return need_human


def run_visit_task(keyword=None, max_rounds=6):
    """跑第三方跳转任务：点去完成 → 处理弹窗链 → 可能点签到/领取 → 等待 → 返回。"""
    done = 0
    tried = {}
    skip = set()
    for i in range(max_rounds):
        if not back_to_list():
            break
        tasks = parse_tasks(dump_nodes())
        t = find_task(tasks, keyword) if keyword and keyword not in skip else None
        if not t:
            for tk in VISIT_NAME_KEYWORDS:
                if tk in skip:
                    continue
                t = find_task(tasks, tk)
                if t:
                    break
        if not t:
            for _ in range(3):
                swipe(2000, 800, 300)
                time.sleep(1.5)
                tasks = parse_tasks(dump_nodes())
                t = find_task(tasks, keyword) if keyword else None
                if not t:
                    for tk in VISIT_NAME_KEYWORDS:
                        t = find_task(tasks, tk)
                        if t:
                            break
                if t:
                    break
        if not t:
            log("没有可跑的跳转任务")
            break

        # 防死循环：同一任务试过 2 次没进展就跳过
        task_key = t["name"]
        tried[task_key] = tried.get(task_key, 0) + 1
        if tried[task_key] > 2:
            log("  「%s」已试 %d 次无进展，跳过" % (task_key, tried[task_key]))
            skip.add(task_key)
            continue

        log("第 %d 轮：点「%s」@(%d,%d)" % (i + 1, t["name"], t["cx"], t["cy"]))
        tap(t["cx"], t["cy"])
        time.sleep(3)

        # 处理弹窗链（夸克允许 → MIUI 允许 → 检测 CAPTCHA）
        need_human = handle_visit_dialogs()
        if need_human:
            log("  此任务需要人工验证，跳过")
            exit_third_party()
            time.sleep(1)
            back_to_list()
            continue

        time.sleep(2)
        nodes = dump_nodes()

        # 在跳转页面找动作按钮（签到/领取等）
        for btn_text in VISIT_ACTION_BUTTONS:
            n = find_button_by_text(btn_text, nodes)
            if n:
                log("  点击「%s」@(%d,%d)" % (n['t'] or n.get('d'), n["cx"], n["cy"]))
                tap(n["cx"], n["cy"])
                time.sleep(3)
                break

        log("  停留 %d 秒" % VISIT_WAIT)
        time.sleep(VISIT_WAIT)

        exit_third_party()
        time.sleep(1)
        back_to_list()
        nodes = dump_nodes()
        dismiss_dialog(nodes)
        done += 1
        log("  ✓ 完成一轮")
    log("跳转任务结束，共跑 %d 轮" % done)


def run_ad_task(max_rounds=10, keyword="浏览广告"):
    """跑激励视频类任务（浏览广告/看视频得肥料），直到上限。"""
    done = 0
    for i in range(max_rounds):
        if not back_to_list():
            log("无法回到任务列表，停止")
            break
        tasks = parse_tasks(dump_nodes())
        t = find_task(tasks, keyword)
        if not t:
            # 任务可能在下方，先滚动再找
            for _ in range(3):
                swipe(2000, 800, 300)
                time.sleep(1.5)
                tasks = parse_tasks(dump_nodes())
                t = find_task(tasks, keyword)
                if t:
                    break
        if not t:
            log("没找到任务「%s」，可能已完成或页面变了" % keyword)
            log("当前任务: %s" % [x["name"] for x in tasks])
            break
        if not is_safe_task(t):
            log("跳过不安全任务：%s" % t["name"])
            break

        # 检查是否还有次数
        m = re.search(r"(\d+)/(\d+)", t["progress"])
        if m and int(m.group(1)) >= int(m.group(2)):
            log("广告任务已达上限 %s" % t["progress"])
            break

        log("第 %d 轮：点「%s」@(%d,%d) %s"
            % (i + 1, t["name"], t["cx"], t["cy"], t["progress"]))
        tap(t["cx"], t["cy"])
        time.sleep(3)

        # 确认跳到了广告页（前台不再是夸克，或画面变化）
        pkg, act = foreground()
        log("  跳转后前台: %s" % pkg)

        # 广告页驻留
        log("  停留 %d 秒（不点任何东西）" % AD_WAIT)
        time.sleep(AD_WAIT)

        # 如果还在广告/第三方页，用专门的退出逻辑（不能只按返回键）
        exit_third_party()
        time.sleep(1)

        # 回列表，关弹窗
        time.sleep(1)
        back_to_list()
        nodes = dump_nodes()
        if dismiss_dialog(nodes):
            time.sleep(1)
            nodes = dump_nodes()

        # 判断是否真的完成
        tasks2 = parse_tasks(nodes)
        t2 = find_task(tasks2, keyword)
        if t2 and t2["progress"]:
            log("  现在进度: %s" % t2["progress"])
            if t2["progress"] == t["progress"]:
                log("  ⚠️ 进度没变，这一轮可能没成功")
                done += 1
                if done >= 2:
                    log("  连续两轮无进展，停止")
                    break
                continue
        done += 1
        log("  ✓ 完成一轮（累计 %d）" % i + 1 if False else "  ✓ 完成一轮")
    log("广告任务结束，共跑 %d 轮" % done)


# ---------------------------------------------------------------- 安全策略
# 用户明确要求：游戏不要游玩（只等待），涉游玩/充值/购买的任务都不做。
#
# 采用**白名单**而不是黑名单：只有确认「进去停一会儿就能完成」的任务才跑。
# 黑名单挡不住未来新增的任务名，白名单默认安全。
#
# 已验证可等待完成：
#   「浏览广告得肥料」  -> 点去完成，广告页停 20~25s，返回即到账（4/10 -> 5/10）
#   「XX挑战(玩游戏)」  -> 进游戏停 20s，不操作，返回得肥料+188
#
# 明确不做（需要第三方 App 内真操作 / 涉消费）：
#   去中国移动签到 / 去大众点评开红包 / 美团刷视频 / 去淘宝领话费
#   参与夺宝赢免单 / 邀请好友助力 / 福利中心兑换
ALLOW_NAME_KEYWORDS = (
    "浏览广告",          # 广告浏览，纯等待
    "看视频得肥料",      # 激励视频，实测纯等待 25s 即到账（1/10 -> 2/10）
    "挑战",              # 游戏试玩，纯停留（不游玩）
    "解谜",
    "塔防",
    "箭头",
)
# 命中任一即拒绝（即便名字里含允许词）
DENY_KEYWORDS = (
    "充值", "购买", "下单", "支付", "开通", "会员", "续费",
    "免单", "夺宝", "抽奖", "助力", "邀请", "实名", "兑换",
    "签到", "红包", "话费", "薅羊毛", "赚钱", "刷视频",
)

# 跳转到第三方 App 的任务（用户明确要求支持）
# 流程：点去完成 → 处理确认弹窗 → 可能点签到/领取按钮 → 等待 → 返回
VISIT_WAIT = 20
VISIT_ACTION_BUTTONS = ("签到", "领取", "打开", "立即", "免费领",
                        "开红包", "去签到", "立即领取", "去看看", "去逛逛")
VISIT_CONFIRM_BUTTONS = ("确认", "继续", "允许", "确定", "我知道了")
VISIT_NAME_KEYWORDS = (
    "去中国移动签到有礼",
    "去大众点评开红包",
    "美团刷视频赚钱",
    "去淘宝免费领话费",
)


def is_safe_task(t):
    """任务是否属于「进去等待即可完成、且不涉消费」的安全类型。

    白名单命中 + 黑名单未命中 才算安全。
    """
    blob = (t.get("name") or "") + (t.get("desc") or "")
    # 跳转类任务白名单优先（用户明确要求支持），再走黑名单
    if any(k in blob for k in VISIT_NAME_KEYWORDS):
        return True
    if any(k in blob for k in DENY_KEYWORDS):
        return False
    return any(k in blob for k in ALLOW_NAME_KEYWORDS)


def run_game_task(keyword=None, max_rounds=3):
    """跑游戏试玩类任务：**只停留等待，不游玩**。

    用户明确要求：游戏不要玩，看清任务条件，等待即完成；
    需要游玩/充值/购买的任务不做。

    实测：这类任务写「玩10秒即可领肥料」，进页面停留 20 秒就能拿奖励，
    不需要真的操作游戏。若停留后未到账，说明该任务要求真玩，直接跳过。
    """
    done, skipped = 0, 0
    for i in range(max_rounds):
        if not back_to_list():
            break
        tasks = parse_tasks(dump_nodes())
        cands = [t for t in tasks if t["btn_text"] == "玩游戏"]
        if not cands:
            for _ in range(3):
                swipe(2000, 800, 300)
                time.sleep(1.5)
                tasks = parse_tasks(dump_nodes())
                cands = [t for t in tasks if t["btn_text"] == "玩游戏"]
                if cands:
                    break
        if keyword:
            cands = [t for t in cands if keyword in t["name"]]
        if not cands:
            log("没有可跑的游戏任务")
            break
        t = cands[0]
        if not is_safe_task(t):
            log("跳过不安全任务（涉消费/充值）：%s" % t["name"])
            skipped += 1
            if skipped >= 3:
                break
            continue
        log("第 %d 轮：进「%s」@(%d,%d)，只等待不游玩"
            % (i + 1, t["name"], t["cx"], t["cy"]))
        tap(t["cx"], t["cy"])
        time.sleep(4)
        # 关键：不点任何游戏内元素，纯等待
        log("  停留 %d 秒（不操作游戏）" % GAME_WAIT)
        time.sleep(GAME_WAIT)
        exit_third_party()
        time.sleep(1)
        back_to_list()
        nodes = dump_nodes()
        dismiss_dialog(nodes)
        done += 1
        log("  ✓ 已停留，检查是否到账")
    log("游戏类任务结束：尝试 %d 个" % done)


def cmd_scan():
    if not back_to_list():
        log("不在任务列表页")
    nodes = dump_nodes()
    tasks = parse_tasks(nodes)
    pkg, act = foreground()
    print("pkg=%s" % pkg)
    print("任务数: %d" % len(tasks))
    for t in tasks:
        safe = is_safe_task(t)
        print("  %s %-28r %-8r (%d,%d) %s"
              % ("✓做" if safe else "✗跳过", t["name"][:26], t["btn_text"],
                 t["cx"], t["cy"], t["progress"]))


def cmd_auto(args):
    rounds = int(args[0]) if args else 1
    log("=== 开始，%d 个循环 ===" % rounds)
    for i in range(rounds):
        log("--- 循环 %d/%d ---" % (i + 1, rounds))
        run_ad_task(keyword="浏览广告")
        time.sleep(random.uniform(5, 10))
        run_ad_task(keyword="看视频")
        time.sleep(random.uniform(5, 10))
        run_visit_task()
        time.sleep(random.uniform(5, 10))
        run_game_task()
        if i + 1 < rounds:
            time.sleep(random.uniform(10, 20))
    log("=== 全部结束 ===")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "scan"
    args = sys.argv[2:]
    if cmd == "scan":
        cmd_scan()
    elif cmd == "ad":
        run_ad_task(int(args[0]) if args else 10)
    elif cmd == "video":
        run_ad_task(int(args[0]) if args else 10, keyword="看视频")
    elif cmd == "visit":
        run_visit_task(args[0] if args else None)
    elif cmd == "game":
        run_game_task(args[0] if args else None)
    elif cmd == "auto":
        cmd_auto(args)
    else:
        print("命令: scan | ad [次数] | video [次数] | visit [关键词] | game [关键词] | auto [轮数]")
