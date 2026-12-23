# OCR Server

轻量级高并发 OCR 服务：本机提供 HTTP 识别接口，并可反向接入公网 Go 中转站。

## 目录结构

| 目录 / 文件 | 说明 | 默认端口 |
| :--- | :--- | :--- |
| [`docker-linux/`](docker-linux/) | Docker（Linux）OCR 节点（推荐部署方式） | HTTP `8001` |
| [`windows/`](windows/) | Windows OCR 节点（微信 PC 版 OCR） | HTTP `8001` |
| [`mac/`](mac/) | macOS OCR 节点（系统 Vision 框架） | HTTP `8000` |
| [`gateway/`](gateway/) | 公网 Go 中转站（HTTP / WebSocket） | HTTP / WS `8080` |
| `benchmark.py` | 接口压测脚本（任意节点通用） | – |

## 文档

- [docker-linux/部署和使用指南.md](docker-linux/部署和使用指南.md)：容器构建、启动、接口、接入中转站
- [windows/Windows安装和使用指南.md](windows/Windows安装和使用指南.md)：Windows 节点安装、本机调用、接入中转站
- [中转站安装和使用指南.md](中转站安装和使用指南.md)：公网网关的编译、部署、接口与排障

## 快速对照

| 角色 | 程序 | 默认端口 |
| :--- | :--- | :--- |
| Docker（Linux）OCR 节点 | `docker-linux/`（`docker compose up -d --build`） | HTTP `8001` |
| Windows OCR 节点 | `python app_wx.py`（在 `windows/` 目录） | HTTP `8001` |
| macOS OCR 节点 | `python3 app_mac.py`（在 `mac/` 目录） | HTTP `8000` |
| 公网中转站 | `gateway/ocr-gateway` | HTTP / WS `8080` |

Windows / macOS 节点本机直连 `POST /ocr` 不需要 Token；Docker 节点（`docker-linux/`）与中转站均须在 `Authorization` 头或 `?token=` 中提供 `OCR_API_TOKEN`。
