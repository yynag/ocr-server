FROM ubuntu:24.04

RUN apt-get -o Acquire::Retries=5 update \
    && apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
        python3 \
        python3-websockets \
        libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY server.py mmmojo_client.py entrypoint.sh /app/
COPY assets/wechat-linux-x64.tar.gz /app/assets/

ENV WXOCR_DIR=/opt/wechat \
    MMMOJO_LIB=/opt/wechat/libmmmojo.so \
    WXOCR_EXE=/opt/wechat/wxocr \
    LD_LIBRARY_PATH=/opt/wechat \
    PORT=8001

EXPOSE 8001

ENTRYPOINT ["/bin/sh", "/app/entrypoint.sh"]
