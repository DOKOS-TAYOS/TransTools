"""UI-thread-owned recording lifecycle, with no Tk calls in worker jobs."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Event, Thread
from typing import Literal
from weakref import WeakKeyDictionary

from utils import AnalysisError, DataStoreError, RecordingError

RecordingKind = Literal["ok", "recording", "analysis", "save", "unexpected"]


@dataclass(frozen=True)
class RecordingOutcome:
    """Bounded worker result; never carries exceptions or tracebacks."""

    kind: RecordingKind
    audio_path: str = ""


class RecordingJob:
    """One non-daemon worker; read terminal result only after joining it."""

    def __init__(self, work: Callable[[Callable[[], None]], str]) -> None:
        self._analyzing = Event()
        self._outcome = RecordingOutcome("unexpected")
        self._thread = Thread(target=self._run, args=(work,), daemon=False)

    def _run(self, work: Callable[[Callable[[], None]], str]) -> None:
        try:
            self._outcome = RecordingOutcome("ok", work(self._analyzing.set))
        except RecordingError:
            self._outcome = RecordingOutcome("recording")
        except AnalysisError:
            self._outcome = RecordingOutcome("analysis")
        except DataStoreError:
            self._outcome = RecordingOutcome("save")
        except BaseException:
            # At the worker boundary, even abnormal termination must yield a
            # bounded result rather than print a potentially private traceback.
            self._outcome = RecordingOutcome("unexpected")

    def start(self) -> None:
        self._thread.start()

    @property
    def analyzing(self) -> bool:
        return self._analyzing.is_set()

    @property
    def running(self) -> bool:
        return self._thread.is_alive()

    def join(self) -> None:
        self._thread.join()

    def result_if_finished(self) -> RecordingOutcome | None:
        if self.running:
            return None
        self.join()
        return self._outcome


class RecordingActivity:
    """One root's recording gate; methods are called only on its UI thread.

    A modal exclusive action (configuration or exit) prevents another job
    starting even if it runs a nested Tk event loop. Closing the root without
    that action still requires shutdown before releasing the profile session.
    """

    def __init__(self) -> None:
        self._job: RecordingJob | None = None
        self._exclusive = False
        self._closing = False

    @property
    def idle(self) -> bool:
        return (
            not self._exclusive and not self._closing
            and (self._job is None or not self._job.running)
        )

    def start(self, work: Callable[[Callable[[], None]], str]) -> RecordingJob | None:
        if not self.idle:
            return None
        if self._job is not None:
            self._job.join()
            self._job = None
        job = RecordingJob(work)
        job.start()
        self._job = job
        return job

    def release(self, job: RecordingJob) -> None:
        if self._job is job and not job.running:
            job.join()
            self._job = None

    @contextmanager
    def exclusive_action(self) -> Iterator[bool]:
        if not self.idle:
            yield False
            return
        if self._job is not None:
            self._job.join()
            self._job = None
        self._exclusive = True
        try:
            yield True
        finally:
            self._exclusive = False

    def shutdown(self) -> None:
        """Wait for capture/processing to finish; never force-cancel a write."""
        self._closing = True
        if self._job is not None:
            self._job.join()
            self._job = None


_ACTIVITIES: WeakKeyDictionary[object, RecordingActivity] = WeakKeyDictionary()


def recording_activity_for(root: object) -> RecordingActivity:
    """Resolve the same per-menu-root gate on the Tk/UI thread."""
    if root not in _ACTIVITIES:
        _ACTIVITIES[root] = RecordingActivity()
    return _ACTIVITIES[root]
