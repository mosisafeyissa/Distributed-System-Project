"""Opt-in stage timings for the disposable gateway smoke run."""

import json
import os
from contextlib import contextmanager
from time import perf_counter


@contextmanager
def stage(name):
    if os.getenv("FREIGHT_AUTH_TIMINGS") != "1":
        yield
        return
    start = perf_counter()
    try:
        yield
    finally:
        print(
            json.dumps(
                {
                    "authStage": name,
                    "worker": os.getpid(),
                    "instance": os.getenv("AUTH_INSTANCE"),
                    "elapsedMs": round((perf_counter() - start) * 1000, 3),
                }
            ),
            flush=True,
        )
