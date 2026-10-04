import pytest

from know_your_project.control.lock import SyncAlreadyRunningError, SyncLock


def test_second_holder_is_refused_until_the_first_releases(tmp_path) -> None:
    first = SyncLock(tmp_path)
    first.acquire()
    try:
        with pytest.raises(SyncAlreadyRunningError), SyncLock(tmp_path):
            pass
    finally:
        first.release()
    with SyncLock(tmp_path):
        pass
