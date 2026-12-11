"""POSIX 进程组的取消与回收。"""

import os
import signal
from subprocess import Popen


def kill_process_group(process: Popen) -> None:
    # 新会话的组 ID 就是子进程 PID。即使组长已退出，组内仍可能有后代。
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    finally:
        process.wait()
