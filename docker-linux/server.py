#!/usr/bin/env python3
"""Docker（Linux）OCR 节点 HTTP 服务。

接口与 Windows 节点一致：
- GET  /healthz -> {"status":"ok"}（就绪）/ 503（免鉴权）
- POST /ocr     -> Body 为图片 Base64（text/plain），返回识别文本
                   须在 Authorization 头（原始值，无 Bearer 前缀）或 ?token= 提供 OCR_API_TOKEN

若设置 OCR_GATEWAY_HOST，则同时作为节点反向连接公网中转站 WebSocket。
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from mmmojo_client import WxOcrClient

PORT = int(os.getenv("PORT", "8001"))
OCR_API_TOKEN = os.getenv("OCR_API_TOKEN", "").strip()
GATEWAY_HOST = os.getenv("OCR_GATEWAY_HOST", "").strip()
GATEWAY_PORT = int(os.getenv("OCR_GATEWAY_PORT", "8080"))

_DATA_URL_PREFIX_RE = re.compile(r"^data:image/(?P<subtype>[a-zA-Z0-9.+-]+);base64,", re.I)
_IMAGE_SUFFIXES = {"png": ".png", "jpeg": ".jpg", "jpg": ".jpg", "webp": ".webp", "bmp": ".bmp", "gif": ".gif"}

logger = logging.getLogger("ocr-server")

_client: WxOcrClient | None = None
_ready = False


def decode_image(payload: str) -> tuple[bytes, str]:
    if not payload or not isinstance(payload, str):
        raise ValueError("图片 Base64 参数缺失或无效")
    b64 = payload.strip()

    suffix = ".png"
    m = _DATA_URL_PREFIX_RE.match(b64)
    if m:
        suffix = _IMAGE_SUFFIXES.get(m.group("subtype").lower(), ".png")
        b64 = b64[m.end():].strip()

    try:
        raw = base64.b64decode(b64, validate=True)
    except Exception as exc:
        raise ValueError("Base64 解码失败，请提供正确的编码格式") from exc
    if not raw:
        raise ValueError("解码后的图片数据为空")
    return raw, suffix


def merge_text(lines: list[dict]) -> str:
    """按行拼接识别文本并去除标点，与 Windows 节点输出保持一致。"""
    texts = []
    for line in lines:
        text = line.get("text")
        if isinstance(text, str) and not text.isspace():
            texts.append(text)
    return re.sub(r"[^\w\s]", "", "".join(texts))


def recognize(payload: str) -> tuple[int, str]:
    """执行一次 OCR，返回 (HTTP 状态码, 响应正文)。"""
    try:
        image_bytes, suffix = decode_image(payload)
    except ValueError as exc:
        return 400, str(exc)

    fd = None
    path = None
    try:
        fd, path = tempfile.mkstemp(prefix="wxocr-", suffix=suffix)
        with os.fdopen(fd, "wb") as fp:
            fp.write(image_bytes)
        fd = None

        started = time.perf_counter()
        result = _client.ocr(path)
        elapsed_ms = (time.perf_counter() - started) * 1000
        err = int(result.get("errcode") or 0)
        if err != 0:
            logger.warning("wxocr 识别失败 错误码=%s 耗时=%.1fms", err, elapsed_ms)
            return 500, f"微信 OCR 识别失败，错误码={err}"
        logger.info("OCR 完成 耗时=%.1fms 图片=%dB 行数=%d", elapsed_ms, len(image_bytes), len(result.get("lines") or []))
        return 200, merge_text(result.get("lines") or [])
    except TimeoutError:
        logger.exception("OCR 响应超时")
        return 500, "OCR 识别超时"
    except Exception:
        logger.exception("OCR 识别失败")
        return 500, "OCR子进程处理失败，请稍后重试"
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ocr-server"

    def log_message(self, fmt, *args):
        logger.info("%s - %s", self.address_string(), fmt % args)

    def _send(self, code: int, body: str, content_type: str) -> None:
        payload = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            if _ready:
                self._send(200, json.dumps({"status": "ok"}, ensure_ascii=False), "application/json")
            else:
                self._send(503, json.dumps({"status": "error", "message": "OCR 服务未就绪"}, ensure_ascii=False), "application/json")
            return
        self._send(404, "Not Found", "text/plain; charset=utf-8")

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path != "/ocr":
            self._send(404, "Not Found", "text/plain; charset=utf-8")
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b""
        if not self._authorized():
            self._send(401, "unauthorized", "text/plain; charset=utf-8")
            return
        payload = raw.decode("utf-8", "replace")
        status, text = recognize(payload)
        self._send(status, text, "text/plain; charset=utf-8")

    def _authorized(self) -> bool:
        provided = ""
        q = parse_qs(urlsplit(self.path).query)
        if q.get("token"):
            provided = q["token"][0].strip()
        if not provided:
            provided = (self.headers.get("Authorization") or "").strip()
        return bool(provided) and hmac.compare_digest(provided, OCR_API_TOKEN)


# ---- 中转站 WebSocket 客户端 -------------------------------------------------
def start_gateway_client() -> None:
    if not GATEWAY_HOST:
        logger.info("未配置 OCR 网关，仅提供本机 HTTP 服务")
        return
    threading.Thread(target=_gateway_thread, daemon=True, name="ocr-gateway-ws").start()


def _gateway_thread() -> None:
    try:
        asyncio.run(_gateway_forever())
    except Exception:
        logger.exception("OCR 网关客户端异常退出")


async def _gateway_forever() -> None:
    try:
        import websockets
    except ImportError:
        logger.error("已配置网关但未安装 websockets")
        return

    url = f"ws://{GATEWAY_HOST}:{GATEWAY_PORT}/ws"
    backoff = 3.0
    while True:
        try:
            logger.info("正在连接 OCR 网关: %s", url)
            async with websockets.connect(url, max_size=20 * 1024 * 1024, ping_interval=20, ping_timeout=20) as ws:
                logger.info("已连接 OCR 网关: %s", url)
                backoff = 3.0
                send_lock = asyncio.Lock()
                inflight: set[asyncio.Task] = set()
                async for raw in ws:
                    task = asyncio.create_task(_handle_gateway_job(ws, send_lock, raw))
                    inflight.add(task)
                    task.add_done_callback(inflight.discard)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("OCR 网关连接断开: %r", exc)
        try:
            await asyncio.sleep(backoff)
        except asyncio.CancelledError:
            raise
        backoff = min(backoff * 2, 30.0)


async def _handle_gateway_job(ws, send_lock: asyncio.Lock, raw) -> None:
    try:
        msg = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except Exception:
        logger.warning("忽略无法解析的网关消息")
        return
    if not isinstance(msg, dict) or msg.get("type") != "ocr":
        return

    req_id = msg.get("id")
    payload = msg.get("payload") or ""
    try:
        status, text = await asyncio.to_thread(recognize, payload)
        ok = 200 <= status < 300
        out = {"id": req_id, "type": "result", "ok": ok, "status": status, "text": text}
        if not ok:
            out["message"] = text
    except Exception:
        logger.exception("WS OCR 任务执行失败")
        out = {"id": req_id, "type": "result", "ok": False, "status": 500,
               "text": "OCR引擎错误", "message": "OCR引擎错误"}
    try:
        async with send_lock:
            await ws.send(json.dumps(out, ensure_ascii=False))
    except Exception:
        logger.warning("回传 OCR 结果失败, id=%s", req_id)


def main() -> None:
    global _client, _ready
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if not OCR_API_TOKEN:
        logger.error("必须设置环境变量 OCR_API_TOKEN，否则拒绝启动")
        sys.exit(1)

    logger.info("正在启动 wxocr 客户端...")
    _client = WxOcrClient()
    _client.start(timeout=float(os.getenv("WXOCR_STARTUP_TIMEOUT_S", "60")))
    _ready = True

    start_gateway_client()

    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    httpd.daemon_threads = True
    logger.info("服务启动，正在监听端口: %s", PORT)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        _client.close()


if __name__ == "__main__":
    main()
