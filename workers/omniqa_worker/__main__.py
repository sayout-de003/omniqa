"""Cloud worker: python -m omniqa_worker, configured with OMNIQA_WORKER_* variables."""

import signal

from .config import WorkerConfig
from .runtime import Worker


def main() -> None:
    worker = Worker(WorkerConfig())
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: worker.stop())
    worker.run_forever()


if __name__ == "__main__":
    main()
