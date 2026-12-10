# 在家用台式机部署 Xiaomi-OCR-0（供笔记本远程调用）

目标：家里的台式机（i5-12400F + 32G + RTX 4060 Ti 8G）跑 OCR，
这台笔记本通过 Tailscale 远程调用。

**没有域名也能做**：Tailscale 组虚拟内网，不需要公网 IP、不需要端口映射。

---

## 一、台式机准备（按顺序做）

### 1. 装 Python 3.13

插件要求 Python 3.13（带 torch + transformers）。

```powershell
winget install Python.Python.3.13
```

装完确认：

```powershell
py -3.13 --version
# 应输出 Python 3.13.x
```

### 2. 建独立环境并装依赖

**不要**装到系统 Python 里，用 venv 隔离。

```powershell
py -3.13 -m venv C:\ocr-env
C:\ocr-env\Scripts\python.exe -m pip install --upgrade pip

# CUDA 版 torch（4060 Ti 用 cu124 轮子最稳）
C:\ocr-env\Scripts\pip.exe install torch torchvision --index-url https://download.pytorch.org/whl/cu124

# 其余依赖
C:\ocr-env\Scripts\pip.exe install transformers pillow pypdfium2 huggingface_hub
```

验证 GPU 可用：

```powershell
C:\ocr-env\Scripts\python.exe -c "import torch; print(torch.__version__, torch.cuda.is_available(), torch.cuda.get_device_name(0))"
# 应输出类似 2.x.x True NVIDIA GeForce RTX 4060 Ti
```

**如果 `cuda.is_available()` 是 False**：说明装成了 CPU 版 torch，重新执行上面那条带 `--index-url` 的命令。

### 3. 下模型权重（约 1.7 GB）

```powershell
C:\ocr-env\Scripts\python.exe -c "from huggingface_hub import snapshot_download as s; s('xiaomi-research/Xiaomi-OCR-0', local_dir=r'C:\Users\%USERNAME%\.dsh\xiaomi-ocr\models\Xiaomi-OCR-0', allow_patterns=['config.json','model.safetensors','tokenizer.json','tokenizer_config.json','processor_config.json','chat_template.jinja'])"
```

国内网络慢的话，先设镜像：

```powershell
$env:HF_ENDPOINT = "https://hf-mirror.com"
```

### 4. 装 DSH 插件

```powershell
git clone https://github.com/ASwang2205/dsh-xiaomi-ocr.git
cd dsh-xiaomi-ocr
pnpm pack
# 产出 dsh-xiaomi-ocr-0.2.0.tgz
```

把 tgz 交给 DSH 的 Plugin Manager 安装，然后**重启 Harness**。

### 5. 配置并试跑

1. DSH →「设置 → 本地 OCR」
2. **Python 路径**填 `C:\ocr-env\Scripts\python.exe`，点「探测 Python」
3. **模型目录**填 `C:\Users\<用户名>\.dsh\xiaomi-ocr\models\Xiaomi-OCR-0`
4. 点「启动」，看服务状态变成「运行中」
5. 用「试运行」填一张手机截图，跑一次

**这一步是关键验收点**：记下耗时和识别准确率。4060 Ti 8G 预计 8~15 秒/张。

---

## 二、组网（Tailscale）

### 两台机器都装

```powershell
winget install Tailscale.Tailscale
```

装完登录**同一个账号**（Google/GitHub/Microsoft 都行）。

### 查台式机的 Tailscale IP

在**台式机**上：

```powershell
tailscale ip -4
# 输出形如 100.101.102.103
```

### 让笔记本能访问台式机的 OCR 端口

插件服务只监听 `127.0.0.1:18765`，外面连不进来。两个办法：

**办法 A：tailscale serve（推荐，自带 HTTPS）**

在台式机上：

```powershell
tailscale serve --bg 18765
# 会给一个 https://<机器名>.<tailnet>.ts.net 地址
```

**办法 B：改监听地址为 0.0.0.0**

改插件 `runtime/server.py` 里的监听地址，让它绑定 `0.0.0.0:18765`。
这样在 Tailscale 内网里可以直接用 `http://100.101.102.103:18765`。

> 注意：只在 Tailscale 内网暴露是安全的（只有你账号下的设备能访问）。
> **绝对不要**做路由器端口映射到公网——该服务没有认证。

### 笔记本上验证连通

```powershell
Test-NetConnection -ComputerName 100.101.102.103 -Port 18765
# TcpTestSucceeded 应为 True
```

---

## 三、笔记本配置

笔记本**不需要**装 torch、不需要下模型，只装插件：

1. DSH →「设置 → 本地 OCR」
2. **后端**选「外部端点」或填 OpenAI 兼容地址：
   ```
   http://100.101.102.103:18765
   ```
   或 serve 给的 https 地址
3. 点「试运行」验证能通

---

## 四、常见问题

| 现象 | 原因与处置 |
| --- | --- |
| `cuda.is_available()` 为 False | 装成了 CPU 版 torch，重装带 `--index-url .../cu124` |
| `未找到本地模型` | 模型目录不对，或下载不完整（应约 1.7GB） |
| `没有找到可用的 Python 运行时` | 设置页填 `C:\ocr-env\Scripts\python.exe` 后点「探测 Python」 |
| `模型加载失败` | 看 `~/.dsh/xiaomi-ocr/logs/server.log`，显存不足时把「最大像素」降到 2.5M |
| 笔记本连不上 | Tailscale 是否同账号登录；`tailscale status` 看两台是否都在线 |
| 速度很慢 | 首次调用要加载模型（2~4 秒）；之后有缓存；截图超过 2.2MP 会降采样 |

---

## 五、成本与注意事项

**硬件**：已有台式机，无需额外投入。4060 Ti 8G 跑 0.8B 模型绰绰有余。

**电费**：i5-12400F + 4060 Ti，OCR 时约 120~180W，待机 40~60W。
按一天用 2 小时算，约 0.3 度电。

**台式机要保持开机**：电源设置里把「睡眠」设为「从不」。
笔记本合盖会睡眠，台式机不受影响。

**安全**：插件服务无认证，只能通过 Tailscale 内网访问。
Tailscale 免费版支持 100 台设备，个人完全够。

**模型许可**：Apache-2.0，可商用。插件代码 MIT。

---

## 六、验收清单

- [ ] 台式机 `torch.cuda.is_available()` 返回 True
- [ ] 模型目录存在 `model.safetensors`（约 1.7GB）
- [ ] DSH 设置页「启动」后状态为「运行中」
- [ ] 「试运行」能识别手机截图，且耗时记录在案
- [ ] 两台机器 Tailscale 都显示在线（`tailscale status`）
- [ ] 笔记本 `Test-NetConnection` 到台式机 18765 端口成功
- [ ] 笔记本 DSH 后端指向台式机后，「试运行」能通
