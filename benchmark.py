"""
Simple OCR benchmark.

Reads a base64 text file and sends it to /ocr with fixed concurrency for a fixed duration.

Usage examples:
- python benchmark.py --file pic.txt --base http://127.0.0.1:8000 --concurrency 8 --time 30
- python benchmark.py --base http://127.0.0.1:3100 --concurrency 20 --time 60
"""

from __future__ import annotations

import argparse
import concurrent.futures
import pathlib
import statistics
import time

import requests

REQUEST_TIMEOUT_S = 30.0


def load_payload(file_path: pathlib.Path) -> str:
    data = file_path.read_text(encoding="utf-8").strip()
    if not data.startswith("data:image"):
        data = f"data:image/png;base64,{data}"
    return data


def send_once(
    url: str,
    payload: str,
    timeout: float,
) -> tuple[bool, int, float, str]:
    start = time.perf_counter()
    try:
        response = requests.post(
            url,
            headers={"Content-Type": "text/plain"},
            data=payload,
            timeout=timeout,
        )
        elapsed = time.perf_counter() - start
        return response.ok, response.status_code, elapsed, ""
    except Exception as exc:
        elapsed = time.perf_counter() - start
        return False, -1, elapsed, f"{type(exc).__name__}: {exc}"


def run_worker(
    url: str,
    payload: str,
    deadline: float,
) -> list[tuple[bool, int, float, str]]:
    results: list[tuple[bool, int, float, str]] = []

    while time.perf_counter() < deadline:
        results.append(send_once(url, payload, REQUEST_TIMEOUT_S))

    return results


def run_benchmark(
    url: str,
    payload: str,
    concurrency: int,
    seconds: float,
) -> None:
    benchmark_start = time.perf_counter()
    deadline = benchmark_start + seconds

    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = [
            executor.submit(run_worker, url, payload, deadline)
            for _ in range(concurrency)
        ]
        results = []
        for future in futures:
            results.extend(future.result())

    benchmark_elapsed = max(time.perf_counter() - benchmark_start, 1e-9)

    total_count = len(results)
    success_count = sum(1 for ok, _status, _elapsed, _err in results if ok)
    ok_lat_ms = [elapsed * 1000 for ok,
                 _status, elapsed, _err in results if ok]
    status_codes: dict[int, int] = {}
    errors: dict[str, int] = {}

    for ok, status, _elapsed, err in results:
        status_codes[status] = status_codes.get(status, 0) + 1
        if not ok and err:
            errors[err] = errors.get(err, 0) + 1

    print(f"URL      : {url}")
    print(f"并发数    : {concurrency}")
    print(f"压测时长  : {seconds:.1f}s")
    print(f"总请求数  : {total_count}")
    print(f"成功数    : {success_count}")
    print(f"总耗时    : {benchmark_elapsed:.3f}s")
    print(f"总QPS     : {total_count / benchmark_elapsed:.2f}")
    print(f"成功QPS   : {success_count / benchmark_elapsed:.2f}")
    print(f"状态码统计: {status_codes}")
    if errors:
        print(f"错误统计  : {errors}")

    if not ok_lat_ms:
        return

    ok_lat_ms.sort()

    def pct(p: float) -> float:
        index = int(round((p / 100.0) * (len(ok_lat_ms) - 1)))
        index = max(0, min(index, len(ok_lat_ms) - 1))
        return ok_lat_ms[index]

    print(
        "耗时(ms): "
        f"最小={ok_lat_ms[0]:.1f} "
        f"平均={statistics.fmean(ok_lat_ms):.1f} "
        f"p50={pct(50):.1f} "
        f"p90={pct(90):.1f} "
        f"p95={pct(95):.1f} "
        f"p99={pct(99):.1f} "
        f"最大={ok_lat_ms[-1]:.1f}"
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Simple OCR concurrency benchmark.")
    parser.add_argument(
        "--file",
        type=pathlib.Path,
        default=pathlib.Path("pic.txt"),
        help="Base64 text file path. Defaults to pic.txt.",
    )
    parser.add_argument(
        "--base",
        default="http://127.0.0.1:8000",
        help="Server base address.",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=10,
        help="Concurrent workers.",
    )
    parser.add_argument(
        "--time",
        type=float,
        default=30.0,
        help="Benchmark duration in seconds.",
    )
    args = parser.parse_args()

    if args.concurrency <= 0:
        parser.error("--concurrency must be > 0")
    if args.time <= 0:
        parser.error("--time must be > 0")

    return args


def main() -> None:
    args = parse_args()
    payload = load_payload(args.file)
    url = f"{args.base.rstrip('/')}/ocr"
    run_benchmark(
        url=url,
        payload=payload,
        concurrency=args.concurrency,
        seconds=args.time,
    )


if __name__ == "__main__":
    print("开始启动")
    main()
