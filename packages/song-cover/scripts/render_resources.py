"""Linux memory admission for the ordinary cover renderer."""
import os
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from cover_progress import JOB_ENV, report


MIN_AVAILABLE_KIB = 2560 * 1024
MODEL_WAIT_SECONDS = 600
POLL_SECONDS = 5
DEADLINE_ENV = "HOSHINO_COVER_DEADLINE_MONOTONIC"


def protect_gateway(score_path=Path("/proc/self/oom_score_adj")):
    if sys.platform.startswith("linux") and int(score_path.read_text()) < 800:
        score_path.write_text("800")


def available_memory_kib(meminfo=Path("/proc/meminfo")):
    for line in meminfo.read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1])
    raise RuntimeError("无法读取服务器可用内存，未启动普通翻唱模型。")


@contextmanager
def model_admission(base):
    """Keep one lease for both alignment passes, including resident ONNX memory."""
    with ExitStack() as resources:
        held = False

        def reserve(*, max_wait=None):
            nonlocal held
            if held or not sys.platform.startswith("linux"):
                return
            import fcntl

            lease = resources.enter_context((base / ".ordinary-model.lock").open("a+b"))
            started = time.monotonic()
            deadline = min(started + MODEL_WAIT_SECONDS, float(os.environ.get(DEADLINE_ENV, "inf")))
            if max_wait is not None:
                deadline = min(deadline, started + max_wait)
            waiting_stage = None
            while True:
                try:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    stage = "waiting_model_slot"
                    reason = "另一个普通翻唱任务仍在使用调音模型"
                else:
                    available = available_memory_kib()
                    if available >= MIN_AVAILABLE_KIB:
                        held = True
                        return waiting_stage is not None
                    fcntl.flock(lease, fcntl.LOCK_UN)
                    stage = "waiting_memory"
                    reason = (f"服务器可用内存 {available // 1024} MiB，"
                              f"低于所需的 {MIN_AVAILABLE_KIB // 1024} MiB")
                if waiting_stage != stage:
                    report(stage)
                    if not os.environ.get(JOB_ENV):
                        print(f"等待调音资源，{reason}，将自动重试。", file=sys.stderr, flush=True)
                    waiting_stage = stage
                now = time.monotonic()
                if now >= deadline:
                    raise RuntimeError(f"等待调音资源已达本次时限，已等待 {int(now - started)} 秒。"
                                       f"{reason}，请稍后重新点歌。")
                time.sleep(min(POLL_SECONDS, deadline - now))

        yield reserve
