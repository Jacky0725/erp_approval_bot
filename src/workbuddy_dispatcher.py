"""Bounded, task-local CLI jobs. Only the owner thread may use the ERP client."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from threading import Event

from workbuddy_consistency import classification_key


class BatchDispatcher:
    def __init__(self, workers):
        self.workers = int(workers)
        if self.workers not in (1, 2, 3):
            raise ValueError("CodeBuddy 并发数必须为 1、2 或 3。")
        self.pool = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="codebuddy")
        self.jobs = {}
        self.session = None
        self.cancel = Event()

    def __enter__(self):
        return self

    def __exit__(self, kind, error, tb):
        self.cancel.set()
        self.pool.shutdown(wait=True, cancel_futures=True)
        if self.session:
            self.session.close()
        if not kind and self.jobs:
            raise RuntimeError("仍有在途批次，结果保留待恢复。")

    def submit(self, state, execute, **options):
        key = state["batch_id"]
        if self.cancel.is_set() or key in self.jobs or len(self.jobs) >= self.workers:
            raise RuntimeError("禁止重复或超额派发。")
        groups = {classification_key(i["input"]) for i in state["items"]}
        if groups & self.reserved():
            raise RuntimeError("另一批次正在处理相同试剂，已停止重复派发。")
        self.jobs[key] = (state, self.pool.submit(execute, state=state, **options), groups)
        print(f"[workbuddy] 并行判定 {len(self.jobs)}/{self.workers}，批次 {key}", flush=True)

    def reserved(self):
        return {group for _, _, groups in self.jobs.values() for group in groups if group}

    def ready(self, *, drain=False):
        if not self.jobs:
            return None
        if drain or len(self.jobs) == self.workers:
            wait([job[1] for job in self.jobs.values()], return_when=FIRST_COMPLETED)
        done = [(state, future) for state, future, _ in self.jobs.values() if future.done()]
        # Surface auth, quota and other failures before issuing new requests.
        done.sort(key=lambda pair: pair[1].exception() is None)
        return done[0][0] if done else None

    def collect(self, state):
        _, future, _ = self.jobs.pop(state["batch_id"])
        return future.result()
