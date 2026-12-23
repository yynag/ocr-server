#!/usr/bin/env python3
"""微信 OCR（Linux）MMMojo 客户端。

通过 libmmmojo.so 拉起同目录的 wxocr 进程并调用其 OCR 服务。
协议来自对 libwxocr.so（微信 Linux 4.1.13）的逆向分析：
- 10001 OCRSupportMessage{supported} 握手（wxocr -> host）
- 10010 ParseOCRReqMessage{task_id, pic_path, ...}（host -> wxocr）
- 10011 ParseOCRRespMessage{task_id, err_code, res{img_width, img_height, lines}}（wxocr -> host）
"""

from __future__ import annotations

import ctypes
import logging
import os
import struct
import threading
import time

logger = logging.getLogger("wxocr.client")

DEFAULT_LIB = os.environ.get("MMMOJO_LIB", "/opt/wechat/libmmmojo.so")
DEFAULT_EXE = os.environ.get("WXOCR_EXE", "/opt/wechat/wxocr")

HANDSHAKE_ID = 10001
REQ_OCR_ID = 10010
RESP_OCR_ID = 10011

_global_mojo_inited = False


def _enc_varint(v: int) -> bytes:
    if v < 0:
        v += 1 << 64
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _field_varint(num: int, val: int) -> bytes:
    return _enc_varint(num << 3) + _enc_varint(val)


def _field_bytes(num: int, data: bytes) -> bytes:
    return _enc_varint((num << 3) | 2) + _enc_varint(len(data)) + data


def _dec_varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = 0
    val = 0
    while True:
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            break
        shift += 7
    return val, i


def _parse_fields(buf: bytes) -> list[tuple[int, int, object]]:
    i = 0
    fields = []
    while i < len(buf):
        key, i = _dec_varint(buf, i)
        fnum, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _dec_varint(buf, i)
            fields.append((fnum, wt, v))
        elif wt == 1:
            fields.append((fnum, wt, buf[i:i + 8]))
            i += 8
        elif wt == 2:
            ln, i = _dec_varint(buf, i)
            fields.append((fnum, wt, buf[i:i + ln]))
            i += ln
        elif wt == 5:
            fields.append((fnum, wt, buf[i:i + 4]))
            i += 4
        else:
            raise ValueError(f"不支持的 protobuf wire type: {wt}")
    return fields


def _get_field(fields, num: int, wt: int | None = None):
    for f, w, v in fields:
        if f == num and (wt is None or w == wt):
            return v
    return None


def _f32(b) -> float:
    return struct.unpack("<f", b)[0] if b else 0.0


def _decode_line(buf: bytes) -> dict:
    lf = _parse_fields(buf)
    text = _get_field(lf, 2, 2)
    return {
        "text": text.decode("utf-8", "replace") if text else "",
        "rate": _f32(_get_field(lf, 3, 5)),
        "left": _f32(_get_field(lf, 5, 5)),
        "top": _f32(_get_field(lf, 6, 5)),
        "right": _f32(_get_field(lf, 7, 5)),
        "bottom": _f32(_get_field(lf, 8, 5)),
    }


def decode_response(buf: bytes) -> dict:
    """解析 ParseOCRRespMessage -> {task_id, errcode, width, height, lines}。"""
    fields = _parse_fields(buf)
    task_id = _get_field(fields, 1, 0)
    err = _get_field(fields, 2, 0)
    if err is not None and err >= (1 << 31):
        err -= 1 << 32
    res = _get_field(fields, 3, 2)
    out = {
        "task_id": task_id,
        "errcode": err if err is not None else 0,
        "width": 0,
        "height": 0,
        "lines": [],
    }
    if res:
        rf = _parse_fields(res)
        out["width"] = _get_field(rf, 4, 0) or 0
        out["height"] = _get_field(rf, 5, 0) or 0
        for fn, wt, val in rf:
            if fn == 3 and wt == 2:
                out["lines"].append(_decode_line(val))
    return out


def encode_request(task_id: int, pic_path: str, t1: int = 1, t2: int = 1, t3: int = 0) -> bytes:
    rt = _field_varint(1, t1) + _field_varint(2, t2) + _field_varint(3, t3)
    return _field_varint(1, task_id) + _field_bytes(2, pic_path.encode()) + _field_bytes(6, rt)


class WxOcrClient:
    """单个 wxocr 子进程（一个 MMMojo 环境）的客户端。同一进程内建议只创建一个实例。"""

    def __init__(self, lib_path: str | None = None, exe_path: str | None = None):
        self.lib_path = lib_path or DEFAULT_LIB
        self.exe_path = exe_path or DEFAULT_EXE
        self._lib = None
        self._env = None
        self._callbacks: list = []
        self._lock = threading.Lock()
        self._pending: dict[int, tuple[threading.Event, list]] = {}
        self._pending_lock = threading.Lock()
        self._handshake_event = threading.Event()
        self._handshake_supported = None
        self._task_seq = 0
        self._started = False

    # ---- ctypes 绑定 --------------------------------------------------------
    def _bind(self) -> None:
        lib = ctypes.CDLL(self.lib_path)
        self._lib = lib

        lib.CreateMMMojoEnvironment.restype = ctypes.c_void_p
        lib.CreateMMMojoEnvironment.argtypes = []

        lib.SetMMMojoEnvironmentCallbacks.restype = None  # variadic
        lib.SetMMMojoEnvironmentInitParams.restype = None  # variadic

        lib.AppendMMSubProcessSwitchNative.restype = None
        lib.AppendMMSubProcessSwitchNative.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]

        lib.StartMMMojoEnvironment.restype = None
        lib.StartMMMojoEnvironment.argtypes = [ctypes.c_void_p]
        lib.StopMMMojoEnvironment.restype = None
        lib.StopMMMojoEnvironment.argtypes = [ctypes.c_void_p]
        lib.RemoveMMMojoEnvironment.restype = None
        lib.RemoveMMMojoEnvironment.argtypes = [ctypes.c_void_p]

        lib.InitializeMMMojo.restype = None
        lib.InitializeMMMojo.argtypes = [ctypes.c_int, ctypes.c_void_p]
        lib.ShutdownMMMojo.restype = None
        lib.ShutdownMMMojo.argtypes = []

        lib.GetMMMojoReadInfoRequest.restype = ctypes.c_void_p
        lib.GetMMMojoReadInfoRequest.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        lib.RemoveMMMojoReadInfo.restype = None
        lib.RemoveMMMojoReadInfo.argtypes = [ctypes.c_void_p]

        lib.CreateMMMojoWriteInfo.restype = ctypes.c_void_p
        lib.CreateMMMojoWriteInfo.argtypes = [ctypes.c_int, ctypes.c_bool, ctypes.c_uint32]
        lib.GetMMMojoWriteInfoRequest.restype = ctypes.c_void_p
        lib.GetMMMojoWriteInfoRequest.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        lib.SendMMMojoWriteInfo.restype = ctypes.c_bool
        lib.SendMMMojoWriteInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p]

    def _read_req(self, read_info) -> bytes:
        n = ctypes.c_uint32(0)
        p = self._lib.GetMMMojoReadInfoRequest(read_info, ctypes.byref(n))
        data = ctypes.string_at(p, n.value) if p and n.value else b""
        self._lib.RemoveMMMojoReadInfo(read_info)
        return data

    # ---- 启动 ----------------------------------------------------------------
    def start(self, timeout: float = 60.0) -> None:
        if self._started:
            return
        if not os.path.isfile(self.lib_path):
            raise RuntimeError(f"未找到 libmmmojo.so: {self.lib_path}")
        if not os.path.isfile(self.exe_path):
            raise RuntimeError(f"未找到 wxocr 可执行文件: {self.exe_path}")

        self._bind()

        CB_PUSH = ctypes.CFUNCTYPE(None, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p)
        CB_SHARED = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p)
        CB_CONN = ctypes.CFUNCTYPE(None, ctypes.c_bool, ctypes.c_void_p)
        CB_VOID = ctypes.CFUNCTYPE(None, ctypes.c_void_p)
        CB_FAIL = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_void_p)
        CB_ERR = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p)

        def on_push(req_id, read_info, user):
            try:
                data = self._read_req(read_info)
            except Exception:
                logger.exception("读取 MMMojo 消息失败 id=%s", req_id)
                return
            if req_id == HANDSHAKE_ID:
                try:
                    sf = _parse_fields(data)
                    self._handshake_supported = bool(_get_field(sf, 1, 0))
                except Exception:
                    self._handshake_supported = False
                self._handshake_event.set()
            elif req_id == RESP_OCR_ID:
                try:
                    tid = _get_field(_parse_fields(data), 1, 0)
                except Exception:
                    logger.exception("解析 OCR 响应 task_id 失败")
                    return
                with self._pending_lock:
                    entry = self._pending.get(tid)
                if entry is not None:
                    entry[1].append(data)
                    entry[0].set()
            else:
                logger.debug("忽略 MMMojo 消息 id=%s len=%d", req_id, len(data))

        def on_pull(req_id, read_info, user):
            try:
                self._read_req(read_info)
            except Exception:
                pass

        def on_shared(req_id, read_info, user):
            return True

        def on_connect(ok, user):
            logger.info("MMMojo 连接状态: %s", bool(ok))

        def on_disconnect(user):
            logger.warning("MMMojo 连接断开")

        def on_launched(user):
            logger.info("wxocr 子进程已启动")

        def on_launch_failed(code, user):
            logger.error("wxocr 子进程启动失败: %s", code)

        def on_error(buf, size, user):
            msg = ctypes.string_at(buf, size) if buf and size else b""
            logger.error("MMMojo 错误: %r", msg)

        cbs = [
            CB_PUSH(on_push), CB_PUSH(on_pull), CB_SHARED(on_shared),
            CB_CONN(on_connect), CB_VOID(on_disconnect), CB_VOID(on_launched),
            CB_FAIL(on_launch_failed), CB_ERR(on_error),
        ]
        self._callbacks = cbs  # 保持引用，防止被回收

        global _global_mojo_inited
        if not _global_mojo_inited:
            self._lib.InitializeMMMojo(0, None)
            _global_mojo_inited = True

        env = self._lib.CreateMMMojoEnvironment()
        if not env:
            raise RuntimeError("CreateMMMojoEnvironment 失败")
        self._env = env

        lib = self._lib
        lib.SetMMMojoEnvironmentCallbacks(ctypes.c_void_p(env), ctypes.c_int(0), ctypes.c_void_p(None))
        for idx, cb in enumerate(cbs, start=1):
            addr = ctypes.cast(cb, ctypes.c_void_p).value
            lib.SetMMMojoEnvironmentCallbacks(ctypes.c_void_p(env), ctypes.c_int(idx), ctypes.c_void_p(addr))

        # kMMHostProcess = 0 -> true
        lib.SetMMMojoEnvironmentInitParams(ctypes.c_void_p(env), ctypes.c_int(0), ctypes.c_int(1))
        # kMMExePath = 2
        lib.SetMMMojoEnvironmentInitParams(
            ctypes.c_void_p(env), ctypes.c_int(2), ctypes.c_char_p(self.exe_path.encode())
        )
        lib.AppendMMSubProcessSwitchNative(ctypes.c_void_p(env), b"no-sandbox", b"")

        lib.StartMMMojoEnvironment(ctypes.c_void_p(env))
        logger.info("MMMojo 环境已启动，等待 wxocr 握手...")

        if not self._handshake_event.wait(timeout):
            raise RuntimeError(f"等待 wxocr 握手超时（{timeout:.0f} 秒）")
        if not self._handshake_supported:
            raise RuntimeError("wxocr 返回 OCR 不支持（OCRSupportMessage.supported=false）")

        logger.info("wxocr 握手成功 supported=true")
        self._started = True

    # ---- OCR -----------------------------------------------------------------
    def ocr(self, image_path: str, timeout: float = 120.0) -> dict:
        if not self._started:
            raise RuntimeError("客户端尚未启动")
        if not os.path.isfile(image_path):
            raise ValueError(f"图片文件不存在: {image_path}")

        with self._lock:
            self._task_seq += 1
            task_id = self._task_seq
            event = threading.Event()
            holder: list = []
            with self._pending_lock:
                self._pending[task_id] = (event, holder)
            try:
                req = encode_request(task_id, os.path.abspath(image_path))
                wi = self._lib.CreateMMMojoWriteInfo(1, False, REQ_OCR_ID)
                if not wi:
                    raise RuntimeError("CreateMMMojoWriteInfo 失败")
                buf = self._lib.GetMMMojoWriteInfoRequest(ctypes.c_void_p(wi), len(req))
                if not buf:
                    raise RuntimeError("GetMMMojoWriteInfoRequest 失败")
                ctypes.memmove(buf, req, len(req))
                # 注意：发送成功后不能再调 RemoveMMMojoWriteInfo，否则会崩溃。
                if not self._lib.SendMMMojoWriteInfo(ctypes.c_void_p(self._env), ctypes.c_void_p(wi)):
                    raise RuntimeError("SendMMMojoWriteInfo 失败")

                if not event.wait(timeout):
                    raise TimeoutError(f"OCR 响应超时（{timeout:.0f} 秒）")
                return decode_response(holder[0])
            finally:
                with self._pending_lock:
                    self._pending.pop(task_id, None)

    def close(self) -> None:
        if self._env and self._lib:
            try:
                self._lib.StopMMMojoEnvironment(ctypes.c_void_p(self._env))
                self._lib.RemoveMMMojoEnvironment(ctypes.c_void_p(self._env))
            except Exception:
                pass
            self._env = None
        if _global_mojo_inited and self._lib:
            try:
                self._lib.ShutdownMMMojo()
            except Exception:
                pass
        self._started = False
