"""回收自测：终态后删除工作文件、保留样张、等待在写任务、失败后重试剩余文件。

这些测试不依赖真实时钟之外的随机性；等待点全部用 ``wait_cleanup`` 或带超时轮询。
"""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

from app import cleanup
from app.jobs import Job, JobManager
from tests.fixtures import build_fixtures


class CleanupFilesystemTests(unittest.TestCase):
    """不经过编排线程，直接对批次对象验证删除/重试的语义。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.manager = JobManager(self.root / "data", stations=2)
        self.job = self.manager.create_job("demo.zip", slot="a")
        # 造出与真实运行一致的工作文件，以及一张要保留的样张。
        self.job.input_zip.write_bytes(b"zip-bytes")
        (self.job.outer_dir / "vol.zip").write_bytes(b"child")
        (self.job.volumes_dir / "v0").mkdir(parents=True)
        (self.job.volumes_dir / "v0" / "page.png").write_bytes(b"png")
        (self.job.thumbs_dir / "v0_0000.jpg").write_bytes(b"thumb")
        (self.job.dir / "proof_sheet.png").write_bytes(b"sheet")

    def tearDown(self) -> None:
        self.manager.shutdown()
        self._tmp.cleanup()

    def _make_undeletable(self) -> Path:
        # 去掉目录写权限：其中文件无法 unlink，目录也无法 rmdir。
        blocker = self.job.thumbs_dir
        blocker.chmod(0o500)
        return blocker

    def test_delete_removes_work_files_but_keeps_sheet(self) -> None:
        targets = [Path(getattr(self.job, attr)) for attr in cleanup.WORK_TARGET_ATTRS]
        result = cleanup.delete_work_files(self.job)
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.remaining, [])
        self.assertGreater(result.deleted_bytes, 0)
        for target in targets:
            self.assertFalse(target.exists(), f"{target} 应已删除")
        self.assertTrue(self.job.sheet_path.is_file(), "样张必须保留")

    def test_partial_failure_reports_reason_then_retry_only_remaining(self) -> None:
        blocker = self._make_undeletable()
        try:
            result = cleanup.delete_work_files(self.job)
        finally:
            pass
        self.assertFalse(result.ok)
        self.assertTrue(result.errors, "应记录清理失败原因")
        # 其余工作文件仍应尽力删掉，只剩被锁住目录里的文件。
        self.assertFalse(self.job.input_zip.exists())
        self.assertTrue((blocker / "v0_0000.jpg").is_file())
        self.assertIn("thumbs/v0_0000.jpg", result.remaining)
        self.assertTrue(self.job.sheet_path.is_file())

        # 根因解除后重试，只删剩余部分即可恢复干净。
        blocker.chmod(0o700)
        retry = cleanup.delete_work_files(self.job)
        self.assertTrue(retry.ok, retry.errors)
        self.assertEqual(retry.remaining, [])
        self.assertFalse(blocker.exists())
        self.assertTrue(self.job.sheet_path.is_file())


class CleanupOrchestrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.manifest = build_fixtures(self.root / "fixtures")
        self.manager = JobManager(self.root / "data", stations=2)

    def tearDown(self) -> None:
        self.manager.shutdown()
        self._tmp.cleanup()

    def _start_batch(self, fixture_key: str, slot: str):
        zip_path = Path(self.manifest[fixture_key])
        job = self.manager.create_job(zip_path.name, slot=slot)
        shutil.copy2(zip_path, job.input_zip)
        self.manager.launch(job)
        return job

    def _wait_cleanup_settled(self, job, timeout: float = 30) -> None:
        """轮询到该批回收离开 pending/running（回到 done/failed）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            with job.lock:
                if job.cleanup_status in ("done", "failed"):
                    return
            time.sleep(0.01)
        raise AssertionError(
            f"批次 {job.id} 回收未结束（cleanup_status={job.cleanup_status}）")

    def test_done_batch_is_reclaimed_and_sheet_still_served(self) -> None:
        job = self._start_batch("batch_a", "a")
        job = self.manager.wait_job(job.id, timeout=120)
        self.assertEqual(job.status, "done", job.error)
        self._wait_cleanup_settled(job, timeout=120)
        job = self.manager.get(job.id)

        self.assertEqual(job.cleanup_status, "done")
        self.assertEqual(job.cleanup_remaining, [])
        self.assertIsNone(job.cleanup_error)
        self.assertFalse(job.input_zip.exists())
        self.assertFalse(job.outer_dir.exists())
        self.assertFalse(job.volumes_dir.exists())
        self.assertFalse(job.thumbs_dir.exists())
        self.assertTrue(job.sheet_path.is_file(), "回收后样张仍应存在")
        self.assertGreater(job.cleanup_deleted_bytes, 0)

        data = job.to_dict()
        self.assertEqual(data["status"], "done")
        self.assertEqual(data["cleanup"]["status"], "done")
        self.assertEqual(data["cleanup"]["label"], "回收完成")
        self.assertEqual(data["cleanup"]["remaining"], [])

    def test_failed_batch_is_reclaimed_but_keeps_failure_result(self) -> None:
        job = self._start_batch("batch_bad", "a")
        job = self.manager.wait_job(job.id, timeout=120)
        self.assertEqual(job.status, "failed")
        original_error = job.error
        failed_pages = [dict(p) for p in job.failed_pages]
        self._wait_cleanup_settled(job, timeout=120)
        job = self.manager.get(job.id)

        self.assertEqual(job.cleanup_status, "done")
        self.assertFalse(job.input_zip.exists())
        self.assertFalse(job.sheet_path.exists())
        # 批次失败结果与报错原样保留，仍可在页面看到失败页清单。
        self.assertEqual(job.status, "failed")
        self.assertEqual(job.error, original_error)
        self.assertEqual([dict(p) for p in job.failed_pages], failed_pages)
        self.assertEqual(job.to_dict()["cleanup"]["status"], "done")

    def test_in_flight_task_blocks_deletion_until_it_finishes(self) -> None:
        """模拟“批次已报错，但已派工任务还在写文件”：先等做完再删。"""
        job = self.manager.create_job("late.zip", slot="a")
        job.input_zip.write_bytes(b"zip")
        order: list[str] = []
        started = threading.Event()

        def slow_writer() -> None:
            started.set()
            time.sleep(0.25)
            order.append("task-finished")
            (job.thumbs_dir / "late.jpg").write_bytes(b"late")

        future = self.manager._submit_job_task(job, slow_writer)
        # 确认工位已开工，避免与“取消未开工任务”的路径竞争，专注验证
        # “已开工任务写完才删”。
        self.assertTrue(started.wait(timeout=5), "慢任务应在工位上开工")
        self.manager._enter_terminal(job, "failed", "演示用失败")

        deadline = time.time() + 5
        saw_waiting = False
        while time.time() < deadline:
            with job.lock:
                if job.cleanup_status == "running" and job.cleanup_waiting_for_tasks:
                    saw_waiting = True
                if job.cleanup_status in ("done", "failed"):
                    break
            time.sleep(0.01)
        self.assertTrue(future.done())
        self._wait_cleanup_settled(job, timeout=10)
        job = self.manager.get(job.id)
        order.append("cleanup-finished")

        self.assertTrue(saw_waiting, "回收应停留在“等待已派工任务”状态")
        self.assertEqual(order, ["task-finished", "cleanup-finished"],
                         "必须先等任务写完，再完成回收")
        self.assertEqual(job.cleanup_status, "done")
        self.assertFalse(job.thumbs_dir.exists())
        # 任务写出的文件被算进回收结果，而不是残留。
        self.assertEqual(job.cleanup_remaining, [])

    def test_cancelled_queued_tasks_never_write_after_cleanup(self) -> None:
        job = self.manager.create_job("queue.zip", slot="a")
        job.input_zip.write_bytes(b"zip")
        wrote: list[str] = []
        gate = threading.Event()

        def writer(name: str) -> None:
            gate.wait(timeout=5)
            (job.thumbs_dir / name).write_bytes(b"x")
            wrote.append(name)

        # 6 个任务在 gate 上排队，确保只有 ≤2 个开工、其余仍在队列中可被取消。
        futures = [self.manager._submit_job_task(job, writer, f"p{i}.jpg")
                   for i in range(6)]
        time.sleep(0.15)
        gate.set()
        self.manager._enter_terminal(job, "failed", "演示用失败")
        self._wait_cleanup_settled(job, timeout=15)
        job = self.manager.get(job.id)
        self.assertEqual(job.cleanup_status, "done")
        self.assertFalse(job.thumbs_dir.exists())
        self.assertEqual(job.cleanup_remaining, [])
        # 回收完成后，没有任何任务再写出文件；被取消的任务确实没有执行。
        cancelled = sum(1 for f in futures if f.cancelled())
        self.assertGreaterEqual(cancelled, 1)
        self.assertLessEqual(len(wrote), 6 - cancelled)

    def test_retry_after_cleanup_failure_keeps_batch_result(self) -> None:
        job = self.manager.create_job("retry.zip", slot="a")
        job.input_zip.write_bytes(b"zip")
        (job.thumbs_dir / "x.jpg").write_bytes(b"thumb")
        job.sheet_url = None

        # 先制造一次删除失败，再让回收线程落到 failed。
        blocker = job.thumbs_dir
        os.chmod(blocker, 0o500)
        try:
            self.manager._enter_terminal(job, "failed", "原批次错误：坏页")
            deadline = time.time() + 10
            while time.time() < deadline:
                with job.lock:
                    if job.cleanup_status in ("done", "failed"):
                        break
                time.sleep(0.01)
            self.assertEqual(job.cleanup_status, "failed")
            self.assertTrue(job.cleanup_error)
            self.assertTrue(job.cleanup_remaining)
            self.assertIn("thumbs/x.jpg", job.cleanup_remaining)
            self.assertEqual(job.status, "failed")
            self.assertEqual(job.error, "原批次错误：坏页")

            os.chmod(blocker, 0o700)
            self.manager.retry_cleanup(job.id)
            deadline = time.time() + 10
            while time.time() < deadline:
                with job.lock:
                    if job.cleanup_status not in ("pending", "running"):
                        break
                time.sleep(0.01)
            job = self.manager.get(job.id)
        finally:
            if blocker.exists():
                os.chmod(blocker, 0o700)

        self.assertEqual(job.cleanup_status, "done")
        self.assertIsNone(job.cleanup_error)
        self.assertEqual(job.cleanup_remaining, [])
        self.assertEqual(job.cleanup_attempts, 2)
        # 重试只清文件，原批次结果/报错不动。
        self.assertEqual(job.status, "failed")
        self.assertEqual(job.error, "原批次错误：坏页")

    def test_cleanup_does_not_block_other_batches(self) -> None:
        """回收在跑（删除阶段被拖住）时，另一批仍能提交、渲染并出样张。"""
        slow_marker = threading.Event()
        slow_for: list[str] = []

        def slow_delete(job) -> None:
            if job.id in slow_for:
                slow_marker.wait(timeout=5)
            return cleanup.delete_work_files(job)

        import app.jobs as jobs_module
        original_delete = jobs_module.delete_work_files
        jobs_module.delete_work_files = slow_delete
        try:
            job = self._start_batch("batch_a", "a")
            slow_for.append(job.id)  # 只拖住 A 的删除，B 的回收照常进行
            job = self.manager.wait_job(job.id, timeout=120)
            deadline = time.time() + 5
            while time.time() < deadline:
                with job.lock:
                    if job.cleanup_status == "running":
                        break
                time.sleep(0.01)
            self.assertEqual(job.cleanup_status, "running")

            other = self._start_batch("batch_b", "b")
            other = self.manager.wait_job(other.id, timeout=120)
            self.assertEqual(other.status, "done", other.error)
            self.assertTrue(other.sheet_path.is_file())
            other_cleanup = self.manager.get(other.id)
            deadline = time.time() + 10
            while time.time() < deadline:
                with other_cleanup.lock:
                    if other_cleanup.cleanup_status in ("done", "failed"):
                        break
                time.sleep(0.01)
            self.assertEqual(other_cleanup.cleanup_status, "done")
        finally:
            jobs_module.delete_work_files = original_delete
            slow_marker.set()

        self._wait_cleanup_settled(job, timeout=10)
        job = self.manager.get(job.id)
        self.assertEqual(job.cleanup_status, "done")


if __name__ == "__main__":
    unittest.main(verbosity=2)
