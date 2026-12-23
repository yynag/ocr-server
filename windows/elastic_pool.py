"""On-demand async pool for independently managed, single-task workers."""
import asyncio
import logging
import time


logger = logging.getLogger(__name__)


class PoolBusy(Exception):
    """No idle worker and the configured instance limit has been reached."""


class WorkerStartupError(Exception):
    """A worker failed both startup attempts."""


class ElasticPool:
    def __init__(self, factory, maximum=100, idle_timeout=300):
        if maximum < 1 or idle_timeout < 0:
            raise ValueError("invalid pool limits")
        self.factory = factory
        self.maximum = maximum
        self.idle_timeout = idle_timeout
        self.workers = set()
        self.idle = []
        self.active = set()
        self.lock = asyncio.Lock()
        self.closing = False
        self.reaper = None
        self.drained = asyncio.Event()
        self.drained.set()
        self.replacements = set()

    async def start(self):
        self.reaper = asyncio.create_task(self._reap(), name="ocr-worker-reaper")

    async def _reserve(self):
        """Atomically reserve capacity before any asynchronous startup work."""
        async with self.lock:
            if self.closing:
                raise PoolBusy()
            if self.idle:
                _, worker = self.idle.pop()
                self.active.add(worker)
                self.drained.clear()
                return worker, False
            if len(self.workers) >= self.maximum:
                raise PoolBusy()
            worker = self.factory()
            self.workers.add(worker)  # Starting workers count toward maximum.
            self.active.add(worker)
            self.drained.clear()
            return worker, True

    async def _create_reserved(self, worker):
        try:
            await worker.start()
            return worker
        except BaseException as exc:
            async with self.lock:
                self.workers.discard(worker)
                self.active.discard(worker)
                if not self.active:
                    self.drained.set()
            try:
                await worker.close()
            except Exception:
                logger.exception("关闭启动失败的 OCR 实例时发生错误")
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise WorkerStartupError(str(exc)) from exc

    async def _acquire(self):
        worker, needs_start = await self._reserve()
        if needs_start:
            return await self._create_reserved(worker)
        return worker

    async def run(self, payload):
        worker = None
        try:
            # Initialization is deliberately outside any queue timeout. At capacity,
            # _reserve rejects immediately rather than queueing the request.
            for attempt in range(2):
                try:
                    worker = await self._acquire()
                    break
                except WorkerStartupError:
                    if attempt:
                        raise
            else:
                raise AssertionError("unreachable")

            return await worker.run(payload)
        except PoolBusy:
            raise
        except WorkerStartupError:
            raise
        except BaseException:
            if worker is not None:
                logger.exception("OCR worker 执行失败，当前请求不重试")
                await self._retire(worker)
                task = asyncio.create_task(self._replace(), name="ocr-worker-replacement")
                self.replacements.add(task)
                task.add_done_callback(self.replacements.discard)
            raise
        finally:
            if worker is not None and worker in self.workers:
                async with self.lock:
                    if worker in self.active:
                        self.active.discard(worker)
                        if not self.active:
                            self.drained.set()
                        if worker in self.workers and not self.closing:
                            self.idle.append((time.monotonic(), worker))

    async def _retire(self, worker):
        async with self.lock:
            self.workers.discard(worker)
            self.active.discard(worker)
            if not self.active:
                self.drained.set()
            self.idle = [(when, item) for when, item in self.idle if item is not worker]
        try:
            await worker.close()
        except Exception:
            logger.exception("回收崩溃的 OCR 实例失败")

    async def _replace(self):
        for attempt in range(2):
            try:
                worker, needs_start = await self._reserve()
                if needs_start:
                    await self._create_reserved(worker)
                async with self.lock:
                    self.active.discard(worker)
                    if not self.active:
                        self.drained.set()
                    if self.closing:
                        self.workers.discard(worker)
                        close_worker = True
                    else:
                        self.idle.append((time.monotonic(), worker))
                        close_worker = False
                if close_worker:
                    await worker.close()
                return
            except (PoolBusy, WorkerStartupError):
                if attempt:
                    logger.exception("OCR 实例重建两次均失败")
            except Exception:
                logger.exception("OCR 实例重建失败")
                if attempt:
                    return

    async def _reap(self):
        while not self.closing:
            await asyncio.sleep(min(1, max(.05, self.idle_timeout / 4)))
            cutoff = time.monotonic() - self.idle_timeout
            async with self.lock:
                expired = [entry for entry in self.idle if entry[0] <= cutoff]
                expired_workers = {worker for _, worker in expired}
                self.idle = [entry for entry in self.idle if entry[1] not in expired_workers]
                self.workers.difference_update(expired_workers)
            await asyncio.gather(
                *(worker.close() for worker in expired_workers), return_exceptions=True
            )

    async def close(self):
        async with self.lock:
            self.closing = True
        if self.reaper:
            self.reaper.cancel()
            await asyncio.gather(self.reaper, return_exceptions=True)
        await self.drained.wait()
        if self.replacements:
            await asyncio.gather(*self.replacements, return_exceptions=True)
        async with self.lock:
            workers = list(self.workers)
            self.workers.clear()
            self.idle.clear()
        await asyncio.gather(*(worker.close() for worker in workers), return_exceptions=True)
