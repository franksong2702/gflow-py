"""Wait for the last queued write only where tests require a final snapshot."""
from gflow import _stats


def settled_report(profile, *, dropped=0):
    writer = _stats._writer(_stats._path(profile))
    # The queue is FIFO. Wait outside its lock and only for this process's writes.
    with writer.lock:
        done = writer.queue[-1][1] if writer.queue else None
    if done is not None:
        assert done.wait(15), "timed out waiting for the local stats writer"
    report = _stats.report(profile)
    assert report["pending_writes"] == 0
    assert report["dropped_writes"] == dropped, dict(writer.failures)
    return report
