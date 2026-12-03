"""批次任务状态与编排。

一个“批次”对应网页上的一个 ZIP 提交槽位；批次内按册划分为若干子 ZIP。
编排流程（每个批次一个独立编排线程，不占用两个工位）：

1. 校验并展开批次外层 ZIP（工位任务）；
2. 发现册级子 ZIP，逐个投递“展开子包”工位任务，读到一个子包就立刻
   把其中每页 PNG 的缩图任务派到同一工位池（流水线）；
3. 收集全部缩图结果：任一页解码失败 -> 记录册名/页名/原因，
   该批标记 failed 且不生成样张；
4. 全部成功 -> 把样张合成也作为工位任务投递，完成后提供下载。

两个批次的编排线程各自投递任务，全部汇入只有 2 个工位的 :class:`StationPool`，
因此两批并行派出的任务共享工位、都能跑完；失败批次不影响另一批。

批次一进入 done/failed 终态就安排回收：由独立的回收线程（不占工位、不阻塞
其它批次）删除该批的上传 ZIP、解包目录与缩图；删除前先取消未开工的工位任务、
等已开工任务做完，确认没有任务还会读写这些文件后再删。样张 PNG 保留在批次
目录根部，原预览/下载链接继续可用。删除出错时批次结果和原报错保持不动，
页面显示清理失败原因与剩余文件，并允许值班员只重试剩余部分。
"""

from __future__ import annotations

import queue
import threading
import time
import uuid
import zipfile
from concurrent.futures import Future, as_completed, wait
from datetime import datetime
from pathlib import Path
from typing import Any

from . import imaging
from .cleanup import delete_work_files, remaining_work_files
from .pool import StationPool

TERMINAL_STATUSES = {"done", "failed"}

CLEANUP_LABELS = {
    "pending": "待回收",
    "running": "回收中",
    "done": "回收完成",
    "failed": "清理失败",
}

STAGE_LABELS = {
    "queued": "排队中",
    "checking": "校验 ZIP",
    "expanding_batch": "展开批次外层包",
    "expanding_volumes": "展开各册子包",
    "rendering": "并行生成缩图",
    "composing": "排版样张 PNG",
    "done": "样张已完成",
    "failed": "处理失败",
}


class Job:
    """单个批次的可变状态（API 线程与编排线程共享，用锁保护）。"""

    def __init__(self, job_id: str, slot: str | None, original_name: str,
                 data_dir: str | Path) -> None:
        self.id = job_id
        self.slot = slot  # "a" / "b" / None（API 直接创建时）
        self.original_name = original_name
        self.dir = Path(data_dir) / job_id
        self.input_zip = self.dir / "input.zip"
        self.outer_dir = self.dir / "outer"
        self.volumes_dir = self.dir / "volumes"
        self.thumbs_dir = self.dir / "thumbs"
        self.sheet_path = self.dir / "proof_sheet.png"

        self.lock = threading.RLock()
        self.status = "processing"  # processing | done | failed
        self.stage = "queued"
        self.error: str | None = None
        self.created_at = time.time()

        self.volumes: list[dict[str, Any]] = []
        self.volumes_total = 0
        self.volumes_expanded = 0
        self.pages_total = 0
        self.pages_processed = 0
        self.pages_ok = 0
        self.pages_failed = 0
        self.failed_pages: list[dict[str, str]] = []
        self.events: list[dict[str, str]] = []
        self.sheet_url: str | None = None

        # 回收状态：pending（终态后排队）→ running → done / failed（可重试）。
        self.cleanup_status = "idle"  # idle | pending | running | done | failed
        self.cleanup_error: str | None = None
        self.cleanup_remaining: list[str] = []
        self.cleanup_deleted_bytes = 0
        self.cleanup_started_at: float | None = None
        self.cleanup_finished_at: float | None = None
        self.cleanup_attempts = 0
        self.cleanup_waiting_for_tasks = 0
        # 本批已投递但尚未完成的工位任务；回收前要确认它们不会再读写工作文件。
        self.pending_futures: set[Future] = set()

    def add_event(self, message: str, level: str = "info") -> None:
        event = {
            "t": datetime.now().strftime("%H:%M:%S"),
            "msg": message,
            "level": level,
        }
        with self.lock:
            self.events.append(event)
            if len(self.events) > 60:
                del self.events[:-60]

    def set_stage(self, stage: str) -> None:
        with self.lock:
            self.stage = stage

    def add_volume(self, name: str, key: str) -> dict[str, Any]:
        volume = {
            "key": key,
            "name": name,
            "status": "expanding",  # expanding | ready
            "pages_total": 0,
            "pages_done": 0,
            "pages": [],  # 内部使用：[{"name","path"}]
        }
        with self.lock:
            self.volumes.append(volume)
            self.volumes_total = len(self.volumes)
        return volume

    def to_dict(self) -> dict[str, Any]:
        with self.lock:
            cleanup = {
                "status": self.cleanup_status,
                "label": CLEANUP_LABELS.get(self.cleanup_status, self.cleanup_status),
                "error": self.cleanup_error,
                "remaining": list(self.cleanup_remaining),
                "deleted_bytes": self.cleanup_deleted_bytes,
                "attempts": self.cleanup_attempts,
                "waiting_for_tasks": self.cleanup_waiting_for_tasks,
                "started_at": self.cleanup_started_at,
                "finished_at": self.cleanup_finished_at,
                "retryable": self.cleanup_status == "failed",
            }
            return {
                "id": self.id,
                "slot": self.slot,
                "name": self.original_name,
                "status": self.status,
                "stage": self.stage,
                "stage_label": STAGE_LABELS.get(self.stage, self.stage),
                "error": self.error,
                "created_at": self.created_at,
                "volumes_total": self.volumes_total,
                "volumes_expanded": self.volumes_expanded,
                "pages_total": self.pages_total,
                "pages_processed": self.pages_processed,
                "pages_ok": self.pages_ok,
                "pages_failed": self.pages_failed,
                "failed_pages": [dict(p) for p in self.failed_pages],
                "volumes": [
                    {
                        "name": v["name"],
                        "status": v["status"],
                        "pages_total": v["pages_total"],
                        "pages_done": v["pages_done"],
                    }
                    for v in self.volumes
                ],
                "events": list(self.events[-12:]),
                "sheet_url": self.sheet_url,
                "cleanup": cleanup,
            }


def render_page_task(src_path: str, thumb_path: str,
                     volume_name: str, page_name: str) -> dict[str, Any]:
    """工位任务：解码一页 PNG 并出缩图。任何解码错误都包装成结果返回。"""
    try:
        imaging.render_thumbnail(src_path, thumb_path)
        return {
            "ok": True,
            "volume": volume_name,
            "page": page_name,
            "thumb": thumb_path,
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001 - 单页失败不能拖垮批次/工位
        return {
            "ok": False,
            "volume": volume_name,
            "page": page_name,
            "thumb": None,
            "error": f"{type(exc).__name__}: {exc}"[:300],
        }


class JobManager:
    """持有全部批次任务与共享工位池。"""

    def __init__(self, data_dir: str | Path = "data", stations: int = 2) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.pool = StationPool(stations=stations, name_prefix="工位")
        self._jobs: dict[str, Job] = {}
        self._jobs_lock = threading.RLock()
        # 回收由独立的单线程串行执行：不占两个工位，也不阻塞其它批次的提交/渲染。
        self._cleanup_queue: "queue.Queue[str | None]" = queue.Queue()
        self._cleanup_closed = False
        self._cleanup_thread = threading.Thread(
            target=self._cleanup_loop, name="batch-cleanup", daemon=True)
        self._cleanup_thread.start()

    # -- 生命周期 -----------------------------------------------------------

    def create_job(self, original_name: str, slot: str | None = None) -> Job:
        job_id = uuid.uuid4().hex[:12]
        job = Job(job_id, slot, original_name, self.data_dir)
        job.dir.mkdir(parents=True, exist_ok=True)
        for directory in (job.outer_dir, job.volumes_dir, job.thumbs_dir):
            directory.mkdir(parents=True, exist_ok=True)
        with self._jobs_lock:
            self._jobs[job_id] = job
        job.add_event(f"已接收批次「{original_name}」，等待调度")
        return job

    def launch(self, job: Job) -> threading.Thread:
        thread = threading.Thread(
            target=self._run_batch, args=(job,),
            name=f"orchestrator-{job.id}", daemon=True,
        )
        thread.start()
        return thread

    def get(self, job_id: str) -> Job | None:
        with self._jobs_lock:
            return self._jobs.get(job_id)

    def list_jobs(self) -> list[Job]:
        with self._jobs_lock:
            return sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)

    def wait_job(self, job_id: str, timeout: float = 120.0,
                 poll: float = 0.05) -> Job:
        return self._wait_for(job_id, lambda job: job.status in TERMINAL_STATUSES,
                              timeout, poll)

    def wait_cleanup(self, job_id: str, timeout: float = 120.0,
                     poll: float = 0.05) -> Job:
        """等回收结束；批次仍在 processing 时先等它到终态。"""
        return self._wait_for(
            job_id,
            lambda job: job.status in TERMINAL_STATUSES
            and job.cleanup_status in ("done", "failed"),
            timeout, poll,
        )

    def _wait_for(self, job_id: str, predicate: Any,
                  timeout: float, poll: float) -> Job:
        deadline = time.time() + timeout
        while time.time() < deadline:
            job = self.get(job_id)
            if job is not None:
                with job.lock:
                    if predicate(job):
                        return job
            time.sleep(poll)
        raise TimeoutError(f"批次 {job_id} 在 {timeout}s 内未结束")

    def shutdown(self, timeout: float = 10.0) -> None:
        """停回收线程与工位池；仍在跑的回收最多等 ``timeout`` 秒。"""
        self._cleanup_closed = True
        self._cleanup_queue.put(None)
        self._cleanup_thread.join(timeout=timeout)
        self.pool.shutdown()

    # -- 回收 ---------------------------------------------------------------

    def _enter_terminal(self, job: Job, status: str, error: str | None = None) -> None:
        """把批次切到 done/failed，并安排回收工作文件。"""
        with job.lock:
            job.status = status
            job.stage = status
            job.error = error[:500] if error else None
            job.cleanup_status = "pending"
        self._cleanup_queue.put(job.id)

    def retry_cleanup(self, job_id: str) -> Job | None:
        """值班员重试：只重新删除仍是剩余项的工作文件。"""
        job = self.get(job_id)
        if job is None:
            return None
        with job.lock:
            if job.status not in TERMINAL_STATUSES:
                raise ValueError("批次尚未结束，不能清理")
            if job.cleanup_status in ("pending", "running"):
                raise ValueError("该批正在回收")
            job.cleanup_status = "pending"
            job.cleanup_error = None
        job.add_event("值班员请求重试清理剩余文件")
        self._cleanup_queue.put(job.id)
        return job

    def _cleanup_loop(self) -> None:
        while True:
            job_id = self._cleanup_queue.get()
            try:
                if job_id is None:
                    return
                job = self.get(job_id)
                if job is not None:
                    self._cleanup_job(job)
            finally:
                self._cleanup_queue.task_done()

    def _wait_for_inflight(self, job: Job, timeout: float = 30.0) -> int:
        """先取消未开工的工位任务，再等已开工任务结束。

        返回仍未能确认结束的任务数（正常应为 0）。缩图任务全部投递完毕后，
        编排线程只在等结果；批次失败提前返回时，队列里未开工的任务可被取消，
        工位不会再执行它们，因此不会在回收期间重新写文件。
        """
        with job.lock:
            futures = [f for f in job.pending_futures if not f.done()]
            if futures:
                job.cleanup_waiting_for_tasks = len(futures)
        if not futures:
            job.cleanup_waiting_for_tasks = 0
            return 0
        for future in futures:
            future.cancel()  # 已开工的无法取消，返回 False 也无妨
        done, not_done = wait(futures, timeout=timeout)
        with job.lock:
            job.pending_futures -= set(done)
            waiting = len(not_done)
            job.cleanup_waiting_for_tasks = waiting
        return waiting

    def _cleanup_job(self, job: Job) -> None:
        with job.lock:
            if job.cleanup_status in ("done", "running"):
                return
            if job.status not in TERMINAL_STATUSES:
                return
            job.cleanup_status = "running"
            job.cleanup_started_at = time.time()
            job.cleanup_finished_at = None
            job.cleanup_attempts += 1
            job.cleanup_error = None
        waiting = self._wait_for_inflight(job)
        if waiting:
            # 有界等待超时仍不确认结束：宁可保留文件，也不误删正在写入的数据。
            with job.lock:
                job.cleanup_status = "failed"
                job.cleanup_error = f"仍有 {waiting} 个工位任务未结束，为避免误删已暂缓清理"
                job.cleanup_remaining = remaining_work_files(job)
                job.cleanup_finished_at = time.time()
            job.add_event(job.cleanup_error, level="error")
            return

        result = delete_work_files(job)
        with job.lock:
            job.cleanup_remaining = list(result.remaining)
            job.cleanup_deleted_bytes += result.deleted_bytes
            job.cleanup_finished_at = time.time()
            job.cleanup_waiting_for_tasks = 0
            if result.ok:
                job.cleanup_status = "done"
                job.cleanup_error = None
            else:
                job.cleanup_status = "failed"
                job.cleanup_error = "；".join(result.errors)[:500] or "仍有文件未能删除"
            cleanup_status = job.cleanup_status
            cleanup_error = job.cleanup_error
            remaining = len(job.cleanup_remaining)
        if cleanup_status == "done":
            job.add_event(
                f"工作文件回收完成：释放 {result.deleted_bytes / 1024 / 1024:.2f} MB，"
                f"样张保留可预览/下载"
            )
        else:
            job.add_event(
                f"清理失败（剩余 {remaining} 项）：{cleanup_error}",
                level="error",
            )

    # -- 编排 ---------------------------------------------------------------

    def _fail(self, job: Job, message: str) -> None:
        job.add_event(f"批次失败：{message}", level="error")
        self._enter_terminal(job, "failed", message)

    def _submit_job_task(self, job: Job, fn: Any, *args: Any, **kwargs: Any) -> Future:
        """投递工位任务并登记到批次，回收前据此确认没有任务仍在读写文件。"""
        future = self.pool.submit(fn, *args, **kwargs)
        with job.lock:
            # 任务可能在拿到锁之前就已结束（回调先跑），这里补一次清理。
            if future.done():
                job.pending_futures.discard(future)
            else:
                job.pending_futures.add(future)
                future.add_done_callback(lambda f: self._forget_future(job, f))
        return future

    @staticmethod
    def _forget_future(job: Job, future: Future) -> None:
        with job.lock:
            job.pending_futures.discard(future)

    def _run_batch(self, job: Job) -> None:
        try:
            self._orchestrate(job)
        except Exception as exc:  # noqa: BLE001 - 编排异常也要落到页面状态
            self._fail(job, f"{type(exc).__name__}: {exc}")

    def _orchestrate(self, job: Job) -> None:
        job.set_stage("checking")
        if not zipfile.is_zipfile(job.input_zip):
            raise ValueError("上传的文件不是有效的 ZIP 压缩包")

        # 1) 展开批次外层 ZIP（工位任务）。
        job.set_stage("expanding_batch")
        job.add_event("ZIP 校验通过，外层包送往工位展开")
        self._submit_job_task(
            job, imaging.safe_extract_zip, job.input_zip, job.outer_dir).result()

        subzips = imaging.discover_subzips(job.outer_dir)

        # 兼容：外层包里没有子 ZIP 时，把外层直接当作一册（内含 PNG）。
        if not subzips:
            direct_pages = imaging.list_png_pages(job.outer_dir)
            if not direct_pages:
                raise ValueError("外层 ZIP 中既没有册级子 ZIP，也没有直接包含 PNG 页面")
            volume_name = Path(job.original_name).stem or "未命名册"
            volume = job.add_volume(volume_name, "v0")
            volume["pages"] = direct_pages
            volume["pages_total"] = len(direct_pages)
            with job.lock:
                job.pages_total += len(direct_pages)
                job.volumes_expanded = 1
                volume["status"] = "ready"
            job.add_event(f"未发现子 ZIP，按单册「{volume_name}」处理，共 {len(direct_pages)} 页")
            thumb_futures = self._dispatch_volume_pages(job, volume)
        else:
            job.add_event(f"外层包展开完成，发现 {len(subzips)} 个册级子 ZIP")
            job.set_stage("expanding_volumes")
            volume_futures: dict[Any, dict[str, Any]] = {}
            for index, (volume_name, subzip_path) in enumerate(subzips):
                key = f"v{index}"
                volume = job.add_volume(volume_name, key)
                dest = job.volumes_dir / key
                future = self._submit_job_task(
                    job, imaging.expand_volume_zip, subzip_path, dest)
                volume_futures[future] = volume

            thumb_futures = []
            # 哪个子包先读完就先派哪一册的缩图，形成流水线。
            for future in as_completed(volume_futures):
                volume = volume_futures[future]
                try:
                    pages = future.result()
                except Exception as exc:  # noqa: BLE001
                    raise RuntimeError(
                        f"册「{volume['name']}」的子 ZIP 展开失败："
                        f"{type(exc).__name__}: {exc}"
                    ) from exc
                volume["pages"] = pages
                volume["pages_total"] = len(pages)
                volume["status"] = "ready"
                with job.lock:
                    job.pages_total += len(pages)
                    job.volumes_expanded += 1
                job.add_event(
                    f"册「{volume['name']}」读取到 {len(pages)} 个 PNG 页，派发缩图任务"
                )
                thumb_futures.extend(self._dispatch_volume_pages(job, volume))

        # 2) 收集缩图结果。
        job.set_stage("rendering")
        for future, volume, page in thumb_futures:
            result = future.result()  # 任务内部已捕获解码异常，不会抛出
            with job.lock:
                job.pages_processed += 1
                volume["pages_done"] += 1
                if result["ok"]:
                    job.pages_ok += 1
                else:
                    job.pages_failed += 1
                    job.failed_pages.append({
                        "volume": result["volume"],
                        "page": result["page"],
                        "error": result["error"] or "解码失败",
                    })
                    job.add_event(
                        f"解码失败：{result['volume']}/{result['page']} — {result['error']}",
                        level="error",
                    )

        # 3) 任一页面失败：该批不出样张。
        if job.pages_failed > 0 or job.failed_pages:
            self._fail(
                job,
                f"{job.pages_failed} 个页面解码失败（详见失败页清单），本批不生成样张",
            )
            return
        if job.pages_total == 0:
            raise ValueError("所有册中都没有 PNG 扫描页，无法生成样张")

        # 4) 全部齐备 -> 排版合成（同样占用两个工位之一）。
        job.set_stage("composing")
        job.add_event("全部缩图齐备，按册名、页名排版样张")
        plan = [
            {
                "name": volume["name"],
                "pages": [
                    {
                        "name": page["name"],
                        "thumb": str(job.thumbs_dir / f"{volume['key']}_{i:04d}.jpg"),
                    }
                    for i, page in enumerate(volume["pages"])
                ],
            }
            for volume in job.volumes
        ]
        self._submit_job_task(
            job,
            imaging.compose_sheet,
            batch_name=Path(job.original_name).stem,
            volumes=plan,
            out_path=job.sheet_path,
        ).result()

        job.sheet_url = f"/api/jobs/{job.id}/sheet"
        job.add_event("样张 PNG 已生成，可在页面下载")
        # 一进入 done 就安排回收工作文件；样张本身保留在批次目录根部。
        self._enter_terminal(job, "done")

    def _dispatch_volume_pages(
        self, job: Job, volume: dict[str, Any]
    ) -> list[tuple[Any, dict[str, Any], dict[str, str]]]:
        """为一册的每一页投递缩图任务，返回 (future, volume, page) 列表。"""
        dispatched: list[tuple[Any, dict[str, Any], dict[str, str]]] = []
        for index, page in enumerate(volume["pages"]):
            thumb_path = job.thumbs_dir / f"{volume['key']}_{index:04d}.jpg"
            future = self._submit_job_task(
                job,
                render_page_task,
                page["path"],
                str(thumb_path),
                volume["name"],
                page["name"],
            )
            dispatched.append((future, volume, page))
        return dispatched
