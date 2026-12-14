# -*- coding: utf-8 -*-
"""用 Windows 自带 OCR（zh-Hans-CN）识别番茄免费小说屏幕上的任务文字。

番茄是自绘界面，uiautomator 抓不到文字，必须靠 OCR。
Windows.Media.Ocr 不需要安装任何东西，中文识别够用。

用法：
    from ocr_win import ocr_screen
    lines = ocr_screen()          # [{"text": "...", "x": 中心x, "y": 中心y, "w":.., "h":..}]
    hit = find_task(lines, "红包10连开")
"""
import subprocess, os, sys, json, time

ADB = r"D:\software\scrcpy\adb.exe"
WORK = r"D:\software\scrcpy\_auto"
os.makedirs(WORK, exist_ok=True)

PS_SCRIPT = r"""
param([string]$ImagePath)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.IRandomAccessStream, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Foundation, ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]

function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}

$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($ImagePath)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync(0)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

$lang = New-Object Windows.Globalization.Language "zh-Hans-CN"
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
if ($null -eq $engine) { Write-Output '{"error":"no engine"}'; exit 1 }

$result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])

$out = @()
foreach ($line in $result.Lines) {
    $words = $line.Words
    if ($words.Count -eq 0) { continue }
    $x1 = 1e9; $y1 = 1e9; $x2 = -1e9; $y2 = -1e9
    foreach ($w in $words) {
        $r = $w.BoundingRect
        if ($r.X -lt $x1) { $x1 = $r.X }
        if ($r.Y -lt $y1) { $y1 = $r.Y }
        if (($r.X + $r.Width) -gt $x2) { $x2 = $r.X + $r.Width }
        if (($r.Y + $r.Height) -gt $y2) { $y2 = $r.Y + $r.Height }
    }
    $out += [PSCustomObject]@{
        text = $line.Text
        x = [int](($x1 + $x2) / 2)
        y = [int](($y1 + $y2) / 2)
        x1 = [int]$x1
        y1 = [int]$y1
        w = [int]($x2 - $x1)
        h = [int]($y2 - $y1)
    }
}
$out | ConvertTo-Json -Compress
"""


def capture(path=None):
    """截屏到本地。"""
    remote = "/sdcard/_ocr.png"
    local = path or os.path.join(WORK, "_ocr.png")
    subprocess.run([ADB, "shell", "screencap -p %s" % remote],
                   capture_output=True, timeout=40)
    subprocess.run([ADB, "pull", remote, local],
                   capture_output=True, timeout=40)
    subprocess.run([ADB, "shell", "rm -f %s" % remote],
                   capture_output=True, timeout=20)
    return local if os.path.exists(local) else None


def ocr_image(image_path):
    """对图片做 OCR，返回行列表。"""
    script_path = os.path.join(WORK, "_ocr.ps1")
    with open(script_path, "w", encoding="utf-8-sig") as f:
        f.write(PS_SCRIPT)

    r = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", script_path, "-ImagePath", image_path],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120)

    out = (r.stdout or "").strip()
    if not out or out.startswith("{"):
        return []
    try:
        data = json.loads(out)
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    return data


def ocr_screen():
    """截图 + OCR，返回识别到的文字行。"""
    p = capture()
    if not p:
        return []
    return ocr_image(p)


def norm(t):
    """去掉 Windows OCR 中文识别结果里的多余空格。"""
    return (t or "").replace(" ", "").replace("\u3000", "").strip()


def find_task(lines, *keywords, min_y=0, max_y=99999):
    """在 OCR 结果里找包含任一关键词的行（忽略空格）。

    返回匹配的行（含坐标）；找不到返回 None。
    """
    for ln in lines:
        t = norm(ln.get("text"))
        if not (min_y <= ln.get("y", 0) <= max_y):
            continue
        for kw in keywords:
            if norm(kw) in t:
                return ln
    return None


def _find_task_old(lines, *keywords, min_y=0, max_y=99999):
    """在 OCR 结果里找包含任一关键词的行。

    返回匹配的行（含坐标）；找不到返回 None。
    """
    for ln in lines:
        t = ln.get("text") or ""
        if not (min_y <= ln.get("y", 0) <= max_y):
            continue
        for kw in keywords:
            if kw in t:
                return ln
    return None


def find_all(lines, *keywords, min_y=0, max_y=99999):
    """找所有匹配的行。"""
    hits = []
    for ln in lines:
        t = norm(ln.get("text"))
        if not (min_y <= ln.get("y", 0) <= max_y):
            continue
        for kw in keywords:
            if norm(kw) in t:
                hits.append(ln)
                break
    return hits


def find_button_near(lines, task_line, keywords=("立即领取", "去", "领", "查看", "打开")):
    """找任务行右侧同一水平线的按钮。

    原理：任务名和按钮在相近的 y 上，按钮 x 更靠右。
    """
    ty = task_line.get("y", 0)
    best = None
    for ln in lines:
        t = norm(ln.get("text"))
        if abs(ln.get("y", 0) - ty) > 60:
            continue
        if ln.get("x", 0) <= task_line.get("x", 0):
            continue
        for kw in keywords:
            if norm(kw) in t:
                return ln
        # 记住最右边的候选
        if best is None or ln.get("x", 0) > best.get("x", 0):
            best = ln
    return best


if __name__ == "__main__":
    print("截屏 + OCR ...")
    t0 = time.time()
    lines = ocr_screen()
    print("识别到 %d 行，耗时 %.1fs" % (len(lines), time.time() - t0))
    print()
    for ln in lines:
        print("  y=%4d x=%4d  %r" % (ln["y"], ln["x"], ln["text"][:50]))
