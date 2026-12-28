"""Cloud worker: python -m omniqa_worker, configured with OMNIQA_WORKER_* variables."""

import signal

from omniqa_contracts import tracing

from .config import VERSION, WorkerConfig
from .runtime import Worker


def main() -> None:
    config = WorkerConfig()
    tracing.setup("omniqa-worker", config.otlp_endpoint, VERSION)
    worker = Worker(config)
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: worker.stop())
    try:
        worker.run_forever()
    finally:
        tracing.shutdown()


if __name__ == "__main__":
    main()
