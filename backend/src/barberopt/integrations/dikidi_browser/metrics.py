"""Sample the worker and its children without recording URLs or arguments."""

from dataclasses import dataclass
from threading import Event, Thread
from time import monotonic
from typing import Self

import psutil


@dataclass(frozen=True, slots=True)
class BrowserMetrics:
    elapsed_seconds: float
    mean_cpu_percent: float
    peak_tree_rss_bytes: int
    mean_tree_rss_bytes: int
    launches: int
    observation_bytes: int
    browser_start_seconds: float = 0
    employees_seconds: float = 0
    services_seconds: float = 0
    schedule_seconds: float = 0
    journal_seconds: float = 0
    journal_cards_seconds: float = 0


class BrowserMeter:
    def __init__(self) -> None:
        self._root = psutil.Process()
        self._stopped = Event()
        self._started = monotonic()
        self._cores_seconds: dict[tuple[int, float], float] = {}
        self._baseline = self._sample()
        self._peak_rss = 0
        self._rss_sum = 0
        self._samples = 0
        self._thread = Thread(target=self._run, daemon=True)

    def _sample(self) -> dict[tuple[int, float], tuple[float, int]]:
        processes = [self._root, *self._root.children(recursive=True)]
        result = {}
        for process in processes:
            try:
                with process.oneshot():
                    times = process.cpu_times()
                    result[(process.pid, process.create_time())] = (
                        times.user + times.system,
                        process.memory_info().rss,
                    )
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return result

    def _observe(self) -> None:
        sample = self._sample()
        rss = sum(rss for _, rss in sample.values())
        self._peak_rss = max(self._peak_rss, rss)
        self._rss_sum += rss
        self._samples += 1
        for key, (cpu, _) in sample.items():
            previous = self._cores_seconds.get(key, 0)
            self._cores_seconds[key] = max(previous, cpu)

    def _run(self) -> None:
        while not self._stopped.is_set():
            self._observe()
            self._stopped.wait(0.10)

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stopped.set()
        self._thread.join()
        self._observe()

    def result(self, launches: int, observation_bytes: int) -> BrowserMetrics:
        elapsed = max(monotonic() - self._started, 0.001)
        cpu = sum(
            max(total - self._baseline.get(key, (0, 0))[0], 0)
            for key, total in self._cores_seconds.items()
        )
        return BrowserMetrics(
            round(elapsed, 2),
            round(cpu / elapsed * 100, 1),
            self._peak_rss,
            round(self._rss_sum / max(self._samples, 1)),
            launches,
            observation_bytes,
        )
