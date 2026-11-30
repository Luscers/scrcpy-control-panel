# scrcpy 控制面板

一个给 [scrcpy](https://github.com/Genymobile/scrcpy) 套的 Windows 图形界面。把常改的参数收进一个面板，并补上 scrcpy 自己没做的几件事：窗口透明度、循环滑动、安全拔线。

![界面截图](docs/screenshot.png)

## 功能

| 类别 | 能力 |
|---|---|
| **显示参数** | 最大尺寸、帧率上限、视频码率 |
| **窗口透明度** | 滑块实时生效，带 5 个预设按钮 |
| **窗口选项** | 置顶、无边框、手机息屏、保持唤醒 |
| **控制选项** | 不传音频、只看不控、显示触摸点 |
| **窗口位置** | 自定义 X/Y，或留空自动 |
| **多设备** | 下拉选择，启动时传 `--serial` |
| **循环滑动** | 后台定时滑动，支持随机间隔和随机轨迹 |
| **安全停止** | 停流 + 清转发 + 清手机端文件 + 停 adb，之后可安全拔线 |
| **系统托盘** | 关窗口缩到托盘，右键菜单启停；滑动中图标带红点并显示次数 |
| **单实例** | 重复双击只会把已有窗口叫到前台，不会开出第二个面板 |

## 为什么不是直接跑 scrcpy

scrcpy 的命令行参数很多，但有几件事它不做：

- **窗口透明度**：scrcpy 没有这个参数，这里通过 Windows 分层窗口属性实现，拖动滑块实时生效，不用重启。
- **循环滑动**：scrcpy 的 `--no-control` 是禁止控制，不是自动滑动。长时间刷页面需要外部定时。
- **安全拔线**：直接拔线 Windows 会提示设备占用。这里先 `adb kill-server` 释放 USB 句柄。

## 直接运行

仓库里已经带了 `scrcpy.exe` 和 `adb.exe`，解压即用：

```
scrcpy-control-panel/
├─ scrcpy控制面板.exe     ← 双击运行
├─ scrcpy.exe             ← 投屏引擎
├─ adb.exe                ← 设备控制
└─ ...dll
```

打包产物默认落在 `dist\scrcpy控制面板.exe`，即使直接从 `dist\` 双击也能跑：程序会自动到上一级目录找 `scrcpy.exe`、`adb.exe` 和 `panel-config.json`。要单独分发时，按上面的结构把 exe 和这些文件放在同一目录即可。

## 从源码运行

需要 Python 3.10+，并安装托盘依赖：

```powershell
pip install -r requirements.txt
python panel.py
```

## 打包成 exe

```powershell
build.cmd
```

产物在 `dist\scrcpy控制面板.exe`。打包用的虚拟环境建在仓库内的 `build-env\`，不污染系统 Python。

## 循环滑动怎么用

面板里的「循环滑动」用 `adb shell input swipe` 执行，不经过 scrcpy 窗口，所以 scrcpy 开不开都能跑。

**注意**：滑动是主机通过 adb 主动下发的，和 USB 是否插着无关。断线期间命令只是失败，重连后继续。所以「不再需要它滑」时一定要点停止或退出面板，别指望拔线能停。

| 参数 | 说明 |
|---|---|
| **方向** | 上、下、左、右 |
| **距离** | 占屏幕高度（竖向）或宽度（横向）的百分比，5-90 |
| **间隔** | 每次滑动的最小间隔，秒 |
| **抖动** | 在间隔上叠加 `0~N` 毫秒的随机量；填 0 就是固定周期 |
| **起点偏移** | 起点在 `±N` 像素内随机，终点按一半偏移 |
| **手势时长** | 单次滑动时长，及其随机抖动 |
| **次数 / 时长** | 两个都填时，哪个先到就停；都不填则一直滑到手动停止 |

**为什么有随机项**：人手不会每次从同一个像素出发、用同样的速度划同样的距离。全部填 0 是固定轨迹，填上偏移和抖动后每次轨迹都不同。

实测（起点偏移 ±80px、时长 ±100ms）6 次滑动：

```
(515,1959) → (524,476)  319ms
(470,1932) → (557,490)  262ms
(580,1901) → (533,505)  359ms
(478,1983) → (511,494)  257ms
(525,1934) → (539,485)  214ms
(540,1978) → (501,491)  264ms
```

## 安全停止

点「安全停止」会依次：

1. 停止 scrcpy 进程
2. `adb forward --remove-all` 清端口转发
3. 删除手机上的 `/data/local/tmp/scrcpy-server*`
4. **`adb kill-server` 释放 USB 接口**
5. 确认 adb 进程已退出，弹窗提示可以拔线

第 4 步是关键：不释放 USB 句柄，Windows 会认为设备仍被占用。

## 已知限制

- **只在 Windows 上测过**。透明度和托盘用了 Win32 API，其它平台需要改。
- **手机需要开「USB 调试」**。小米/红米还要开「USB 调试（安全设置）」，否则 `input tap` 报 `SecurityException: INJECT_EVENTS permission`。
- **一次只能跑一个滑动循环**。两个定时器同时操作一块屏幕会互相干扰，所以新的启动会替换旧的。
- **一个目录只允许一个面板实例**。重复启动会把已有窗口叫到前台（包括缩在托盘里的情况），不会新开一个。这样也保证同一时刻只有一个面板在发滑动命令。
- **`phone_input` 类的中文输入**不在此面板范围内，`adb shell input text` 不支持 CJK。

## 目录

```
panel.py            主程序
build.cmd           一键打包
requirements.txt    托盘依赖
icon.ico            应用图标
scrcpy.exe          scrcpy 主程序（Apache-2.0）
scrcpy-server       推送到手机的服务端（Apache-2.0）
adb.exe             Android platform-tools（Apache-2.0）
LICENSE.txt         scrcpy 的 Apache-2.0 许可
```

## 第三方组件

- **scrcpy** — [Genymobile/scrcpy](https://github.com/Genymobile/scrcpy)，Apache-2.0
- **Android platform-tools (adb)** — Google，Apache-2.0

两者的二进制随仓库分发，许可证见 `LICENSE.txt` 与各自上游仓库。

## 许可

本仓库的 `panel.py` 等自有代码采用 MIT。随仓库分发的 scrcpy 与 adb 二进制保留其原始 Apache-2.0 许可。
