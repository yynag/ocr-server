#!/bin/sh
# 启动时解压微信 OCR 运行文件（wxocr / libwxocr.so / libmmmojo.so / ocr_model）。
set -eu

DATA_DIR="${WXOCR_DIR:-/opt/wechat}"
ASSETS="${WXOCR_ASSETS:-/app/assets/wechat-linux-x64.tar.gz}"

if [ ! -x "$DATA_DIR/wxocr" ]; then
    echo "[entrypoint] 解压微信 OCR 运行文件到 $DATA_DIR"
    mkdir -p "$DATA_DIR"
    tar -xzf "$ASSETS" -C "$DATA_DIR"
    chmod +x "$DATA_DIR/wxocr"
fi

exec python3 /app/server.py
