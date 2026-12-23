#!./env/bin/python3

import base64
import logging
import os
import re
from contextlib import asynccontextmanager

import anyio
import uvicorn
from fastapi import Body, FastAPI
from fastapi.responses import PlainTextResponse

# PyObjC frameworks for macOS Vision OCR
import CoreFoundation
import Quartz
import Vision
import objc

logger = logging.getLogger("ocr-server")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper())

_DATA_URL_PREFIX_RE = re.compile(
    r"^data:image/[^;]+;base64,", flags=re.IGNORECASE)

# Reuse the same env vars for concurrency & timeout
ENGINE_POOL_SIZE = int(os.getenv("ENGINE_POOL_SIZE", "1"))
OCR_TIMEOUT_S = float(os.getenv("OCR_TIMEOUT_S", "30"))
VISION_MODE = os.getenv("VISION_MODE", "accurate").lower()

_pool_initialized = False
_thread_limiter = anyio.CapacityLimiter(max(1, ENGINE_POOL_SIZE))


def _log_runtime_config() -> None:
    """输出服务启动时的运行配置日志"""
    logger.info("Mac Vision OCR 并发上限：%s", ENGINE_POOL_SIZE)
    logger.info("单次OCR超时：%ss", OCR_TIMEOUT_S)
    logger.info("Vision 识别模式：%s", VISION_MODE.upper())


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """FastAPI 生命周期管理：服务启动时打印配置并完成初始化标志"""
    global _pool_initialized
    if not _pool_initialized:
        _log_runtime_config()
        # macOS Vision 引擎由系统底层统一调度，无需提前显式加载模型权重文件
        _pool_initialized = True
    yield


app = FastAPI(lifespan=lifespan)


def _decode_image(b64: str) -> bytes:
    """清理 Base64 Data URL 前缀并将字符串解码为原始二进制图片字节流"""
    if not b64 or not isinstance(b64, str):
        raise ValueError("图片 Base64 数据缺失或无效")
    b64_clean = _DATA_URL_PREFIX_RE.sub("", b64)
    try:
        raw = base64.b64decode(b64_clean, validate=True)
    except Exception as e:
        raise ValueError("Base64 解码失败") from e
    return raw


def _handle_result(texts: list[str]) -> str:
    """将 Vision 提取到的多段文本拼接并清洗非字词字符，保持与其它后端实现相同的行为"""
    if not texts:
        return ""
    merged = "".join(s for s in texts if not s.isspace())
    # 过滤掉标点符号与特殊字符，仅保留字母、数字、下划线及空白字符
    return re.sub(r"[^\w\s]", "", merged)


def _run_ocr(img_bytes: bytes) -> str:
    """
    在线程池中同步执行 macOS Vision OCR 识别。
    使用 PyObjC Autorelease Pool 显式释放底层 Objective-C 临时对象，防止子线程内存泄漏。
    """
    with objc.autorelease_pool():
        # 1. 通过 Quartz 将内存字节流转换为 CGDataProvider 与 CGImage
        cf_data = CoreFoundation.CFDataCreate(None, img_bytes, len(img_bytes))
        data_provider = Quartz.CGDataProviderCreateWithCFData(cf_data)
        img_src = Quartz.CGImageSourceCreateWithDataProvider(data_provider, None)
        if not img_src:
            raise ValueError("无法从图片字节流创建数据源")

        cg_image = Quartz.CGImageSourceCreateImageAtIndex(img_src, 0, None)
        if not cg_image:
            raise ValueError("无法将图片数据解码为 CGImage 图像对象")

        # 2. 创建并配置 Vision 文本识别请求 (VNRecognizeTextRequest)
        request = Vision.VNRecognizeTextRequest.alloc().init()
        if VISION_MODE == "fast":
            request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelFast)
        else:
            request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)

        # 3. 设置识别的目标语言与语言纠错
        try:
            request.setRecognitionLanguages_(["zh-Hans", "zh-Hant", "en-US"])
            request.setUsesLanguageCorrection_(True)
        except Exception as e:
            logger.warning("设置识别语言失败：%s", e)

        # 4. 初始化图像请求句柄并同步执行 OCR
        handler = Vision.VNImageRequestHandler.alloc(
        ).initWithCGImage_options_(cg_image, None)
        success, error = handler.performRequests_error_([request], None)

        if not success:
            raise RuntimeError(f"Vision OCR 识别失败：{error}")

        # 5. 提取最高的置信度文本候选结果
        results = request.results()
        texts = []
        if results:
            for observation in results:
                candidates = observation.topCandidates_(1)
                if candidates:
                    texts.append(candidates[0].string())

        return _handle_result(texts)


@app.get("/healthz")
def healthz():
    """服务健康检查接口"""
    return PlainTextResponse("ok", media_type="text/plain; charset=utf-8")


@app.post("/ocr", response_class=PlainTextResponse)
async def ocr(payload: str = Body(..., media_type="text/plain")):
    """
    OCR 识别 HTTP 接口：接收 Base64 字符串，将其送入子线程执行 Vision OCR 识别并返回清洗后的文本。
    """
    try:
        img = _decode_image(payload)
    except ValueError as e:
        logger.warning("无效的图片请求体：%s", e)
        return PlainTextResponse("图片预处理失败", status_code=400)

    try:
        # 使用 anyio 限制并发数并防止阻塞主事件循环，配合超时控制
        with anyio.fail_after(OCR_TIMEOUT_S):
            text = await anyio.to_thread.run_sync(
                _run_ocr,
                img,
                limiter=_thread_limiter,
            )
    except TimeoutError:
        logger.warning("OCR 识别超时（单次超时限制 %s 秒）", OCR_TIMEOUT_S)
        return PlainTextResponse("OCR识别超时", status_code=504)
    except ValueError as e:
        # 由 CGImage 无法解码等问题引发的非法输入异常归类为 400
        logger.warning("OCR 输入图片解析失败：%s", e)
        return PlainTextResponse("图片预处理失败", status_code=400)
    except RuntimeError:
        logger.exception("OCR 运行期异常")
        return PlainTextResponse("OCR引擎错误", status_code=500)
    except Exception:
        logger.exception("OCR 引擎未知异常")
        return PlainTextResponse("OCR引擎错误", status_code=500)

    return PlainTextResponse(text, media_type="text/plain; charset=utf-8")


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    logger.info("监听地址：%s", port)
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=port,
        log_level="info",
        workers=1,
    )


# ==============================================================================
# macOS Native Vision OCR 使用指南与技术说明
# ==============================================================================
#
# 一、 环境准备与依赖安装
# ------------------------------------------------------------------------------
# 1. 系统要求：macOS 10.15+ (支持 Apple Silicon M1/M2/M3/M4 及 Intel)
# 2. Python 要求：Python 3.9+
# 3. 安装依赖命令：
#    pip install -e ".[mac]"
#    或手动安装：
#    pip install fastapi uvicorn anyio requests colorlog pydantic pyobjc-core pyobjc-framework-Quartz pyobjc-framework-Vision
#
# 二、 运行方式与启动命令
# ------------------------------------------------------------------------------
# 1. 默认启动 (高精度模式，端口 8000)：
#    python3 app_mac.py
#
# 2. 快速模式启动 (适用于低延迟/实时截屏/高吞吐场景)：
#    VISION_MODE=fast PORT=8000 python3 app_mac.py
#
# 三、 环境变量配置说明
# ------------------------------------------------------------------------------
# | 环境变量         | 默认值   | 说明                                                        |
# | :--------------- | :------- | :---------------------------------------------------------- |
# | PORT              | 8000     | HTTP 服务监听端口                                            |
# | VISION_MODE       | accurate | accurate (高精度 ~800ms) / fast (极速 ~70-90ms)             |
# | ENGINE_POOL_SIZE  | 1        | 并发限制，建议保持 1 (底层 Apple ANE 串行调度，避免排队超时) |
# | OCR_TIMEOUT_S     | 30       | 单次识别超时秒数                                             |
# | LOG_LEVEL         | INFO     | 日志级别 (DEBUG / INFO / WARNING / ERROR)                   |
#
# 四、 模式对比与适用场景
# ------------------------------------------------------------------------------
# | 运行模式 | 精度特征                                | 单图延迟    | 适用场景               |
# | :------- | :-------------------------------------- | :---------- | :--------------------- |
# | ACCURATE | 极高，支持细小文字、小字和艺术字完整识别| ~800ms      | 票据、发票、精密录入   |
# | FAST     | 中等，仅提取显著大字，避免低效小字检索 | ~70ms-90ms  | 实时抓屏、大字预检     |
#
# 五、 接口规范与测试调用
# ------------------------------------------------------------------------------
# 1. 健康检查：GET /healthz  -> 返回 text/plain ("ok")
# 2. OCR 识别：POST /ocr    -> Header: Content-Type: text/plain, Body: Base64 编码
#
# 3. cURL 测试命令 (pic.txt 内含图片 Base64)：
#    curl -X POST "http://127.0.0.1:8000/ocr" -H "Content-Type: text/plain" --data-binary "@pic.txt"
#
# 4. Python 调用示例：
#    import base64, requests
#    with open("test.png", "rb") as f:
#        b64 = base64.b64encode(f.read()).decode("utf-8")
#    res = requests.post("http://127.0.0.1:8000/ocr", data=b64, headers={"Content-Type": "text/plain"})
#    print(res.text)
#
# 六、 性能压测命令
# ------------------------------------------------------------------------------
# 在仓库根目录执行: python3 benchmark.py --file pic.txt --base http://127.0.0.1:8000 --concurrency 10 --time 30
#
# 七、 核心机制 FAQ
# ------------------------------------------------------------------------------
# Q: 为什么 ENGINE_POOL_SIZE 默认设为 1？
# A: macOS Vision 引擎在底层依赖共享神经元处理器 (ANE) 串行调度。若并行提交多个请求，
#    系统底层排队会导致每个请求的物理耗时累加拉长。在应用层设为 1 排队能保障最快、最稳定的响应。
# ==============================================================================