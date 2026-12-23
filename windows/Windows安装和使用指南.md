# Windows OCR 节点安装和使用指南

本指南面向高性能 Windows 电脑：安装微信 OCR 服务，既可本机 HTTP 调用，也可反向接入公网中转站。

```
客户端 ──HTTP──► 公网中转站 ──WebSocket──► Windows OCR 节点
                      ▲
本机/局域网 ──HTTP POST /ocr──┘（本机接口始终保留）
```

## 1. 适用场景

| 模式 | `gateway_host` | 说明 |
| :--- | :--- | :--- |
| 仅本机 | 留空 | 只在 Windows 本机或局域网提供 `POST /ocr` |
| 接入中转站 | 填写公网 IP | 本机 HTTP 仍可用，同时主动连接中转站 WebSocket |

接入中转站前，请先按《中转站安装和使用指南》把网关跑起来。

## 2. 环境准备

1. 操作系统：Windows 10 / Windows 11 或对应 Windows Server，**64 位**。
2. 安装 Python 3：
   - 到 [Python 官网](https://www.python.org/downloads/windows/) 下载安装包。
   - 安装时勾选 **"Add Python 3.x to PATH"**。
   - **主版本、位数必须与 `wcocr.pyd` 编译所用 Python 一致**（与开发机保持同一版本最稳妥）。安装后执行：

```powershell
python --version
```

## 3. 安装微信并触发 OCR 插件

微信 OCR 的 `wxocr.dll` 不随安装包完整附带，必须先在本机触发一次下载：

1. 安装官方电脑版微信并登录。
2. 向任意聊天窗口发送一张带文字的图片。
3. 打开该图片，右键选择 **“提取文字”**。
4. 提取成功即表示插件已下载。

## 4. 查找路径

### 4.1 微信安装目录 `WECHAT_DIR`

默认类似：

```text
C:\Program Files\Tencent\Weixin\4.1.9.30
```

该目录中应能看到 `WeChat.exe`。版本号以本机实际安装为准。

### 4.2 微信 OCR DLL `WXOCR_EXE`

资源管理器地址栏输入：

```text
%APPDATA%\Tencent\xwechat\XPlugin\Plugins\WeChatOcr
```

进入 `[版本号]\extracted\wxocr.dll`，复制该文件的**绝对路径**。例如：

```text
C:\Users\Administrator\AppData\Roaming\Tencent\xwechat\XPlugin\Plugins\WeChatOcr\8082\extracted\wxocr.dll
```

## 5. 拷贝程序文件

从仓库的 `windows/` 目录拷出以下文件，放到 Windows 机器上的部署目录（例如 `D:\ocr-server`）：

| 文件 | 是否必需 | 说明 |
| :--- | :--- | :--- |
| `app_wx.py` | 必需 | 主程序（含接入中转站的 WebSocket 客户端） |
| `elastic_pool.py` | 必需 | OCR 实例池 |
| `config.example.yaml` | 必需 | 配置模板，复制为 `config.yaml` 后填写 |
| `requirements.txt` | 必需 | Python 依赖 |
| `wcocr.pyd` | 必需 | 与微信 DLL 的桥接扩展 |

无需拷贝仓库里的 `gateway/`、`docker-linux/`、`mac/`、`.venv/`。到 Windows 上按第 7 节在部署目录新建 `.venv`。`wcocr.pyd` 仍放在 `app_wx.py` 同目录，不要放进 `.venv`。微信本体与 OCR 插件必须使用本机已安装的那一份。

**以后更新代码：只替换 `app_wx.py`，不要覆盖已经填好的 `config.yaml`。**

## 6. 修改配置

首次部署时，将 `config.example.yaml` 复制为同目录的 `config.yaml`，用记事本打开填写：

```yaml
wxocr_exe: 'C:\Users\Administrator\AppData\Roaming\Tencent\xwechat\XPlugin\Plugins\WeChatOcr\8082\extracted\wxocr.dll'
wechat_dir: 'C:\Program Files\Tencent\Weixin\4.1.9.30'

port: 8001
log_level: INFO
wxocr_max_instances: 100
wxocr_idle_timeout_s: 300

gateway_host: ""      # 接入中转站时填写公网 IP，例如 "203.0.113.10"
gateway_port: 8080    # 与中转站 PORT 一致
```

说明：

- Windows 路径用单引号包起来即可，例如 `'C:\Users\...'`。不要写成 Python 的 `r"..."`，否则会把 `r"` 也当成路径的一部分。
- `wxocr_exe`、`wechat_dir` 必须改成第 4 步查到的真实路径。
- 仅本机使用时，`gateway_host` 保持空字符串。
- 接入中转站时填写网关公网 IP；也可用环境变量 `OCR_GATEWAY_HOST`、`OCR_GATEWAY_PORT` 临时覆盖。
- Uvicorn 固定使用一个工作进程；OCR 实例从 0 开始按需创建，空闲 300 秒后回收，最多 100 个。

## 7. 安装依赖并启动

在 `D:\ocr-server` 空白处按住 `Shift`，右键选择 **“在此处打开 PowerShell 窗口”**：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app_wx.py
```

说明：

- 依赖装在项目目录下的 `.venv`，不写入系统 Python。
- 不要使用 `Activate.ps1`，以免被 PowerShell 执行策略拦截。
- 以后每次启动都用 `.\.venv\Scripts\python.exe app_wx.py`，不要再用系统里的 `python` / `pip`。
- 若 `.venv` 已存在，可跳过 `python -m venv .venv`，直接安装或启动。

成功日志示例：

```text
INFO:ocr-server:服务启动，正在监听端口: 8001 (Uvicorn 工作进程数: 1)
INFO:ocr-server:微信 OCR 进程已准备就绪，进程PID列表: [...]
INFO:ocr-server:OCR 网关: ws://203.0.113.10:8080
INFO:ocr-server:正在连接 OCR 网关: ws://203.0.113.10:8080/ws
INFO:ocr-server:已连接 OCR 网关: ws://203.0.113.10:8080/ws
```

未配置网关时，不会出现“正在连接 OCR 网关”日志，这是正常现象。

窗口不要关闭。需要停止时在该窗口按 `Ctrl+C`。

## 8. 本机接口使用

本机 HTTP **不需要 Token**。默认监听 `8001`。

### 8.1 健康检查

```powershell
Invoke-RestMethod -Uri "http://127.0.0.1:8001/healthz" -Method Get
```

就绪时返回 JSON：`{"status":"ok"}`。

### 8.2 OCR 识别

测试样例 `pic.txt` 请自行准备：任意带文字的图片转成纯 Base64 保存为 `pic.txt`（可带 `data:image/png;base64,` 前缀），例如 PowerShell：

```powershell
[Convert]::ToBase64String([IO.File]::ReadAllBytes("test.png")) | Set-Content pic.txt
```

```powershell
Invoke-RestMethod -Uri "http://127.0.0.1:8001/ocr" -Method Post -ContentType "text/plain; charset=utf-8" -InFile "pic.txt"
```

或：

```powershell
curl.exe -X POST "http://127.0.0.1:8001/ocr" -H "Content-Type: text/plain" --data-binary "@pic.txt"
```

局域网其他机器访问时，把 `127.0.0.1` 换成这台 Windows 的内网 IP，并在 Windows 防火墙放行 TCP `8001`。

## 9. 接入中转站

1. 确认中转站已启动，且安全组 / 防火墙放行了网关端口（默认 `8080`）。
2. 将 `config.yaml` 中的 `gateway_host` 设为中转站公网 IP，`gateway_port` 与中转站一致。
3. 重新运行 `.\.venv\Scripts\python.exe app_wx.py`。
4. 在中转站查看日志，应出现 `OCR 节点已接入`。
5. 客户端不要再打 Windows 的 `8001`，改为调用中转站（见《中转站安装和使用指南》）。本机 `8001` 仍可留作排障。

断线后节点会自动重连，无需手工干预。

## 10. 常见问题

| 现象 | 处理 |
| :--- | :--- |
| `未找到指定的微信 OCR DLL` | `WXOCR_EXE` 路径错误，或尚未用微信“提取文字”下载插件 |
| `未找到指定的微信安装目录` | `WECHAT_DIR` 不是含 `WeChat.exe` 的版本目录 |
| `ImportError: DLL load failed` / 无法加载 `wcocr` | Python 版本或 32/64 位与 `wcocr.pyd` 不匹配 |
| `已配置网关但未安装 websockets` | 在 `app_wx.py` 所在目录执行 `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`。若 `.venv` 不存在，先执行 `python -m venv .venv` |
| 日志反复“网关连接断开” | 检查网关是否在跑、公网 IP/端口是否正确、VPS 是否放行入站 |
| 中转站 `/healthz` 一直 `no worker` | Windows 进程未启动，或 `config.yaml` 中 `gateway_host` 仍为空 |
| `未找到配置文件` | 未将 `config.example.yaml` 复制为 `config.yaml` |
| 本机 `8001` 能识别、中转站不能 | 节点未连上网关；看 Windows 侧是否有“已连接 OCR 网关” |
| 启动后立刻退出 | 看控制台完整报错；确认在 `app_wx.py` 所在目录执行 |

## 11. 安全注意

- 本机 `POST /ocr` 无 Token，不要把 `8001` 直接暴露到公网。对外统一走中转站。
- 中转站 WebSocket 按当前方案不鉴权，Windows 机器应只连接自己的网关 IP。
