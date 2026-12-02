import threading

REINDEX_REQUIRED_ERROR = (
    "Данные восстановлены; требуется повторная переиндексация Elasticsearch."
)


class MaintenanceState:
    def __init__(self) -> None:
        self._operation_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._active = False
        self._search_stale = False

    def acquire(self) -> bool:
        if not self._operation_lock.acquire(blocking=False):
            return False
        with self._state_lock:
            self._active = True
        return True

    def release(self) -> None:
        with self._state_lock:
            self._active = False
        self._operation_lock.release()

    @property
    def active(self) -> bool:
        with self._state_lock:
            return self._active

    def set_search_stale(self, value: bool) -> None:
        with self._state_lock:
            self._search_stale = value

    @property
    def search_stale(self) -> bool:
        with self._state_lock:
            return self._search_stale


maintenance_state = MaintenanceState()
