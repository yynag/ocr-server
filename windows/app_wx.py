#!./env/bin/python3

import asyncio
import base64
import json
import logging
import multiprocessing as mp
import os
import re
import tempfile
import threading
import time
from multiprocessing.connection import Connection
from contextlib import asynccontextmanager
from typing import Optional
from elastic_pool import ElasticPool, PoolBusy, WorkerStartupError

import uvicorn
from fastapi import Body, FastAPI
from fastapi.responses import JSONResponse, PlainTextResponse

_CONFIG_FILE = "config.yaml"


def _config_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), _CONFIG_FILE)


def _load_yaml_config() -> dict:
    """从程序同目录的 config.yaml 读取部署参数。"""
    path = _config_path()
    example = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.example.yaml")
    if not os.path.isfile(path):
        raise RuntimeError(
            f"未找到配置文件: {path}。请复制 {example} 为 config.yaml 后填写本机路径。"
        )
    try:
        import yaml
    except ImportError as exc:
        raise RuntimeError("未安装 PyYAML，请执行: pip install -r requirements.txt") from exc
    with open(path, encoding="utf-8") as fp:
        data = yaml.safe_load(fp)
    if not isinstance(data, dict):
        raise RuntimeError(f"配置文件格式无效: {path}")
    return data


_PY_RAW_PATH_RE = re.compile(r"^r(['\"])(.*)\1$")
_QUOTED_PATH_RE = re.compile(r"^(['\"])(.*)\1$")


def _normalize_path(value: str) -> str:
    """去掉误从 Python 拷来的 r\"...\" 包装，得到真实文件系统路径。"""
    value = value.strip()
    match = _PY_RAW_PATH_RE.match(value)
    if match:
        value = match.group(2)
    else:
        match = _QUOTED_PATH_RE.match(value)
        if match:
            value = match.group(2)
    return os.path.expandvars(value.strip())


def _cfg_str(data: dict, key: str, default: str = "") -> str:
    value = data.get(key, default)
    if value is None:
        return default
    return str(value).strip()


def _cfg_path(data: dict, key: str, default: str = "") -> str:
    return _normalize_path(_cfg_str(data, key, default))


def _cfg_int(data: dict, key: str, default: int) -> int:
    value = data.get(key, default)
    if value is None or value == "":
        return default
    return int(value)


def _cfg_float(data: dict, key: str, default: float) -> float:
    value = data.get(key, default)
    if value is None or value == "":
        return default
    return float(value)


_cfg = _load_yaml_config()

WXOCR_EXE = _cfg_path(_cfg, "wxocr_exe")
WECHAT_DIR = _cfg_path(_cfg, "wechat_dir")
UVICORN_WORKERS = 1
WXOCR_MAX_INSTANCES = _cfg_int(_cfg, "wxocr_max_instances", 100)
WXOCR_IDLE_TIMEOUT_S = _cfg_float(_cfg, "wxocr_idle_timeout_s", 300.0)
PORT = _cfg_int(_cfg, "port", 8001)
LOG_LEVEL = _cfg_str(_cfg, "log_level", "INFO") or "INFO"
GATEWAY_HOST = _cfg_str(_cfg, "gateway_host")
GATEWAY_PORT = _cfg_int(_cfg, "gateway_port", 8080)
WORKER_STARTUP_TIMEOUT_S = _cfg_float(_cfg, "worker_startup_timeout_s", 30.0)
TEMP_DELETE_RETRIES = _cfg_int(_cfg, "temp_delete_retries", 10)
TEMP_DELETE_RETRY_DELAY_S = _cfg_float(_cfg, "temp_delete_retry_delay_s", 0.2)
SLOW_REQUEST_THRESHOLD_MS = _cfg_float(_cfg, "slow_request_threshold_ms", 10000.0)

logger = logging.getLogger("ocr-server")
logging.basicConfig(level=LOG_LEVEL.upper())

_DATA_URL_PREFIX_RE = re.compile(
    r"^data:image/(?P<subtype>[^;]+);base64,",
    flags=re.IGNORECASE,
)
_IMAGE_SUFFIXES = {  # 将 data URL 里的图片子类型映射为临时文件后缀。
    "bmp": ".bmp",
    "gif": ".gif",
    "jpeg": ".jpg",
    "jpg": ".jpg",
    "png": ".png",
    "webp": ".webp",
}

_pool: Optional[ElasticPool] = None
_ready = False


def _log_runtime_config() -> None:
    """打印当前服务的核心配置参数。"""
    logger.info("Uvicorn 工作进程数 (uvicorn workers): %s", UVICORN_WORKERS)
    logger.info("微信 OCR 实例上限: %s", WXOCR_MAX_INSTANCES)
    logger.info("实例空闲回收时间: %ss", WXOCR_IDLE_TIMEOUT_S)
    logger.info("单实例启动超时: %ss", WORKER_STARTUP_TIMEOUT_S)
    logger.info("慢请求警告阈值: %sms", SLOW_REQUEST_THRESHOLD_MS)
    logger.info("微信 OCR DLL 路径: %s", WXOCR_EXE)
    logger.info("微信安装目录: %s", WECHAT_DIR)
    host, port = _gateway_addr()
    if host:
        logger.info("OCR 网关: ws://%s:%s", host, port)
    else:
        logger.info("OCR 网关: 未配置")


def _validate_runtime_config() -> None:
    """校验启动配置环境，必须为 Windows 且文件存在。"""
    if os.name != "nt":
        raise RuntimeError("该程序 (app_wx.py) 仅支持 Windows 运行环境")
    if not WXOCR_EXE:
        raise RuntimeError("请在 config.yaml 填写微信 OCR DLL 的路径 (wxocr_exe)")
    if not os.path.isfile(WXOCR_EXE):
        raise RuntimeError(f"未找到指定的微信 OCR DLL 文件: {WXOCR_EXE}")
    if not WECHAT_DIR:
        raise RuntimeError("请在 config.yaml 填写微信安装目录 (wechat_dir)")
    if not os.path.isdir(WECHAT_DIR):
        raise RuntimeError(f"未找到指定的微信安装目录: {WECHAT_DIR}")
    if WXOCR_MAX_INSTANCES <= 0 or WXOCR_IDLE_TIMEOUT_S < 0:
        raise RuntimeError("微信 OCR 实例配置无效")


def _decode_image(b64: str) -> tuple[bytes, str]:
    """解码 Base64 编码的图片，支持处理 Data URL 的前缀。"""
    if not b64 or not isinstance(b64, str):
        raise ValueError("图片 Base64 参数缺失或无效")
    b64 = b64.strip()

    suffix = ".png"
    match = _DATA_URL_PREFIX_RE.match(b64)
    if match:
        suffix = _IMAGE_SUFFIXES.get(match.group("subtype").lower(), ".png")
        b64 = b64[match.end():].strip()

    try:
        raw = base64.b64decode(b64, validate=True)
    except Exception as exc:
        raise ValueError("Base64 解码失败，请提供正确的编码格式") from exc

    if not raw:
        raise ValueError("解码后的图片数据为空")
    return raw, suffix


def _write_temp_image(image_bytes: bytes, suffix: str) -> str:
    """将解码后的图片字节流写入操作系统的临时文件中。"""
    fd, path = tempfile.mkstemp(prefix="wxocr-", suffix=suffix or ".png")
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(image_bytes)
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return path


def _decode_and_write_temp_image(b64: str) -> tuple[str, int]:
    """在默认线程池中解码并落盘，返回 (临时路径, 图片字节数)。"""
    image_bytes, suffix = _decode_image(b64)
    return _write_temp_image(image_bytes, suffix), len(image_bytes)


def _delete_temp_file(path: Optional[str]) -> None:
    """尝试删除临时图片文件，并在遭遇权限冲突时重试。"""
    if not path:
        return

    for attempt in range(TEMP_DELETE_RETRIES + 1):
        try:
            os.unlink(path)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if attempt >= TEMP_DELETE_RETRIES:
                logger.warning("删除临时图片失败 (权限被拒绝，重试用尽): %s", path, exc_info=True)
                return
            time.sleep(TEMP_DELETE_RETRY_DELAY_S)
        except OSError:
            logger.warning("删除临时图片失败 (系统错误): %s", path, exc_info=True)
            return


def _schedule_temp_file_cleanup(path: Optional[str]) -> None:
    """在一个独立的后台线程中异步清理临时图片文件，防止阻塞主循环。"""
    if not path:
        return
    threading.Thread(
        target=_delete_temp_file,
        args=(path,),
        daemon=True,
        name="wxocr-temp-cleanup",
    ).start()


def _worker_process(conn, ocr_exe: str, wechat_dir: str) -> None:
    wcocr = None
    try:
        import wcocr as engine
        wcocr = engine
        if not wcocr.init(ocr_exe, wechat_dir):
            raise RuntimeError("微信 OCR DLL 初始化失败 (wcocr.init 返回 False)")
        conn.send(("ready", os.getpid()))
        while True:
            message = conn.recv()
            if message is None:
                break
            try:
                result = wcocr.ocr(message)
                if not isinstance(result, dict):
                    raise RuntimeError("微信 OCR 返回了无效的识别结果类型")
                code = int(result.get("errcode", 0))
                if code:
                    raise RuntimeError(f"微信 OCR 识别失败，错误码={code}")
                conn.send(("result", _merge_text(result)))
            except Exception as exc:
                conn.send(("error", str(exc)))
    except Exception as exc:
        try:
            conn.send(("startup_error", str(exc)))
        except Exception:
            pass
    finally:
        if wcocr is not None:
            try:
                wcocr.destroy()
            except Exception:
                pass
        conn.close()


class OCRWorker:
    def __init__(self):
        self.process = None
        self.conn = None

    async def start(self):
        ctx = mp.get_context("spawn")
        parent, child = ctx.Pipe()
        self.conn = parent
        self.process = ctx.Process(target=_worker_process, args=(child, WXOCR_EXE, WECHAT_DIR))
        try:
            self.process.start()
            child.close()
            kind, data = await asyncio.wait_for(asyncio.to_thread(parent.recv), WORKER_STARTUP_TIMEOUT_S)
            if kind != "ready":
                raise RuntimeError(data)
        except Exception:
            child.close()
            await self.close()
            raise

    async def run(self, path):
        await asyncio.to_thread(self.conn.send, path)
        try:
            kind, data = await asyncio.wait_for(asyncio.to_thread(self.conn.recv), 24 * 3600)
        except Exception as exc:
            raise RuntimeError(f"OCR 子进程意外退出: {exc}") from exc
        if kind != "result":
            raise RuntimeError(data)
        return data

    async def close(self):
        process, conn = self.process, self.conn
        if conn:
            try: conn.send(None)
            except Exception: pass
            conn.close()
        if process:
            await asyncio.to_thread(process.join, 5)
            if process.is_alive():
                process.terminate(); await asyncio.to_thread(process.join)


def _merge_text(result: dict) -> str:
    """从 OCR 结果字典中提取并拼接所有识别到的文字。"""
    texts = []
    for block in result.get("ocr_response") or []:
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        if isinstance(text, str) and not text.isspace():
            texts.append(text)
    merged = "".join(texts)
    return re.sub(r"[^\w\s]", "", merged)


def _run_ocr(image_path: str) -> str:
    """在 Worker 进程中执行单次图片 OCR 识别任务。"""
    if _worker_wcocr is None:
        raise RuntimeError("微信 OCR Worker 尚未初始化")

    result = _worker_wcocr.ocr(image_path)
    if not isinstance(result, dict):
        raise RuntimeError("微信 OCR 返回了无效的识别结果类型")

    errcode = result.get("errcode", 0)
    try:
        errcode = int(errcode)
    except Exception as exc:
        raise RuntimeError(f"微信 OCR 返回了无效的错误码 (errcode): {errcode}") from exc

    if errcode != 0:
        raise RuntimeError(f"微信 OCR 识别失败，错误码={errcode}")

    return _merge_text(result)


def _gateway_addr() -> tuple[str, int]:
    """读取网关地址：环境变量优先于配置区常量。"""
    host = os.getenv("OCR_GATEWAY_HOST", GATEWAY_HOST).strip()
    raw_port = os.getenv("OCR_GATEWAY_PORT", str(GATEWAY_PORT)).strip()
    try:
        port = int(raw_port)
    except ValueError:
        port = GATEWAY_PORT
    return host, port


_GATEWAY_RECONNECT_MIN_S = 3.0
_GATEWAY_RECONNECT_MAX_S = 30.0
_GATEWAY_WS_MAX_SIZE = 20 * 1024 * 1024


def _start_gateway_client() -> Optional[asyncio.Task]:
    """若已配置网关地址，则在当前事件循环中启动 WebSocket 重连任务。"""
    host, port = _gateway_addr()
    if not host:
        logger.info("未配置 OCR 网关，仅提供本机 HTTP 服务")
        return None
    url = f"ws://{host}:{port}/ws"
    return asyncio.create_task(_run_gateway_forever(url), name="ocr-gateway-ws")


async def _stop_gateway_client(task: Optional[asyncio.Task]) -> None:
    """取消网关客户端后台任务。"""
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def _run_gateway_forever(url: str) -> None:
    """保持与中转站的 WebSocket 连接，断线后指数退避重连。"""
    try:
        import websockets
    except ImportError:
        logger.error("已配置网关但未安装 websockets，请执行: pip install websockets")
        return

    backoff = _GATEWAY_RECONNECT_MIN_S
    while True:
        try:
            logger.info("正在连接 OCR 网关: %s", url)
            async with websockets.connect(
                url,
                max_size=_GATEWAY_WS_MAX_SIZE,
                ping_interval=20,
                ping_timeout=20,
            ) as ws:
                logger.info("已连接 OCR 网关: %s", url)
                backoff = _GATEWAY_RECONNECT_MIN_S
                send_lock = asyncio.Lock()
                inflight: set[asyncio.Task] = set()
                async for raw in ws:
                    task = asyncio.create_task(
                        _handle_gateway_job(ws, send_lock, raw),
                        name="ocr-gateway-job",
                    )
                    inflight.add(task)
                    task.add_done_callback(_gateway_job_done(inflight))
        except asyncio.CancelledError:
            raise
        except (
            TimeoutError,
            OSError,
            websockets.ConnectionClosed,
            websockets.InvalidHandshake,
        ):
            # 网络和 WebSocket 连接故障是预期情况，按退避策略静默重试。
            pass
        except Exception:
            logger.exception("OCR 网关循环发生意外错误，%.1f 秒后重试", backoff)
        try:
            await asyncio.sleep(backoff)
        except asyncio.CancelledError:
            raise
        backoff = min(backoff * 2, _GATEWAY_RECONNECT_MAX_S)


async def _handle_gateway_job(ws, send_lock: asyncio.Lock, raw) -> None:
    """处理中转站下发的单次 OCR 任务并回传结果。"""
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        msg = json.loads(raw)
    except Exception:
        logger.warning("忽略无法解析的网关消息")
        return

    if not isinstance(msg, dict):
        return

    if msg.get("type") != "ocr":
        return

    req_id = msg.get("id")
    payload = msg.get("payload") or ""
    try:
        status, text = await _recognize(payload)
        ok = 200 <= status < 300
        out = {
            "id": req_id,
            "type": "result",
            "ok": ok,
            "status": status,
            "text": text,
        }
        if not ok:
            out["message"] = text
    except Exception:
        logger.exception("WS OCR 任务执行失败")
        out = {
            "id": req_id,
            "type": "result",
            "ok": False,
            "status": 500,
            "text": "OCR引擎错误",
            "message": "OCR引擎错误",
        }

    try:
        async with send_lock:
            await ws.send(json.dumps(out, ensure_ascii=False))
    except Exception:
        logger.warning("回传 OCR 结果失败, id=%s", req_id)


def _gateway_job_done(inflight: set[asyncio.Task]):
    """释放已完成任务并消费未处理异常，避免断线后出现未检索异常告警。"""
    def _on_done(task: asyncio.Task) -> None:
        inflight.discard(task)
        if task.cancelled():
            return
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            logger.error("网关 OCR 任务意外失败", exc_info=(type(exc), exc, exc.__traceback__))

    return _on_done


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """FastAPI 生命周期管理：在启动时创建进程池，在关闭时清理。"""
    global _pool, _ready

    _validate_runtime_config()
    _log_runtime_config()

    _ready = False
    _pool = ElasticPool(OCRWorker, WXOCR_MAX_INSTANCES, WXOCR_IDLE_TIMEOUT_S)
    await _pool.start()

    ws_task = None
    try:
        _ready = True
        ws_task = _start_gateway_client()
        yield
    finally:
        await _stop_gateway_client(ws_task)
        _ready = False
        if _pool is not None:
            await _pool.close()
            _pool = None


app = FastAPI(lifespan=lifespan)


@app.get("/healthz")
async def healthz():
    """健康检查接口，仅返回当前状态。"""
    if not _ready:
        return JSONResponse({"status": "error", "message": "OCR 服务未就绪"}, status_code=503)
    return JSONResponse({"status": "ok"})


async def _recognize(payload: str) -> tuple[int, str]:
    """执行一次 OCR 识别，返回 (HTTP 状态码, 响应正文)，供本机 HTTP 与网关 WS 复用。"""
    temp_path: Optional[str] = None
    cleanup_registered = False
    task_started_at = 0.0
    image_size = 0

    try:
        if _pool is None or not _ready:
            logger.error("微信 OCR 服务尚未就绪")
            return 500, "OCR 引擎未准备就绪"

        temp_path, image_size = await asyncio.to_thread(_decode_and_write_temp_image, payload)

        task_started_at = time.perf_counter()
        text = await _pool.run(temp_path)
        cleanup_registered = True
        elapsed_ms = (time.perf_counter() - task_started_at) * 1000
        if elapsed_ms >= SLOW_REQUEST_THRESHOLD_MS:
            logger.warning("检测到慢 OCR 请求: 耗时=%.1fms 图片大小=%s", elapsed_ms, image_size)
        return 200, text

    except PoolBusy:
        return 429, "现在忙，请稍后再试"
    except WorkerStartupError:
        logger.exception("OCR 实例启动失败两次，请开发人员处理")
        return 500, "OCR实例启动失败，请通知开发人员处理"

    except ValueError:
        return 400, "图片解析失败，请检查格式"
    except Exception:
        logger.exception("OCR worker 执行失败")
        return 500, "OCR子进程处理失败，请稍后重试"
    finally:
        if not cleanup_registered:
            _schedule_temp_file_cleanup(temp_path)


@app.post("/ocr", response_class=PlainTextResponse)
async def ocr(payload: str = Body(..., media_type="text/plain")):
    """处理并识别通过 HTTP POST 发送来的 Base64 图像数据。"""
    status, text = await _recognize(payload)
    return PlainTextResponse(text, status_code=status, media_type="text/plain; charset=utf-8")


if __name__ == "__main__":
    workers = 1
    logger.info("服务启动，正在监听端口: %s (Uvicorn 工作进程数: %s)", PORT, workers)
    uvicorn.run(
        "app_wx:app",
        host="0.0.0.0",
        port=PORT,
        log_level="error",
        workers=workers,
    )
