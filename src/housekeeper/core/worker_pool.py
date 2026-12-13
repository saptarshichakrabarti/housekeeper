from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from queue import SimpleQueue
from typing import TypeVar

T = TypeVar("T")
U = TypeVar("U")


def bounded_map(
    fn: Callable[[T], U], items: Iterable[T], workers: int = 1, queue_size: int = 1000
) -> Iterable[U]:
    """Map with bounded in-flight futures, avoiding unbounded task queues.

    Yields results as they complete. Completions arrive on a queue fed by done-callbacks, so each
    result costs O(1). ``concurrent.futures.wait`` over every pending future made each completion
    O(queue_size): invisible while the consumer was slower than the workers (results arrived in
    bursts) and dominant once the consumer got fast, because every result then paid for its own
    pass over ~1,000 futures while holding the GIL. An early exit (exception or closed generator)
    cancels tasks that have not started instead of hashing files nobody will consume.
    """
    iterator = iter(items)
    done: SimpleQueue[Future[U]] = SimpleQueue()
    inflight = 0
    pool = ThreadPoolExecutor(max_workers=max(1, workers))
    try:
        for _ in range(max(1, queue_size)):
            try:
                future = pool.submit(fn, next(iterator))
            except StopIteration:
                break
            inflight += 1
            future.add_done_callback(done.put)
        while inflight:
            future = done.get()
            inflight -= 1
            yield future.result()
            try:
                follow_up = pool.submit(fn, next(iterator))
            except StopIteration:
                continue
            inflight += 1
            follow_up.add_done_callback(done.put)
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
