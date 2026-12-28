# -*- coding: utf-8 -*-
"""煋鉴 Xinpect - gunicorn 配置（docker-deploy 专用）。

为什么需要这个文件：`gunicorn app:app` 不会执行 app.py 的
`if __name__ == "__main__"`，建表、扫描器校验、队列调度器、补单循环原来
在容器里全部不会发生——排队任务没人认领。这里用 gunicorn 的两个钩子补齐：

  on_starting  master 里、fork worker 之前：建表 + 校验引擎，不启线程；
  post_fork    每个 worker 各调一次：抢 flock 启调度器，只有拿到锁的 worker
               真正运行，其余 worker 不启动任何后台线程。

worker 被回收后新 worker 会再次 post_fork，锁释放后自动接管调度器。
"""

import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


def on_starting(server):
    from app import init_runtime
    init_runtime()


def post_fork(server, worker):
    from app import start_runtime_services
    start_runtime_services()
