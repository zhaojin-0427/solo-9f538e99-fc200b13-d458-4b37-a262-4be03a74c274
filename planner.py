"""跨请求的重算协调。

需求：
- 网页查桶况（GET /api/state）永不等求解；
- 领料 / 上报最多等“当前这一轮”求解，后来的重算不能插队；
- 桶况与未领袋完全相同的并发重算只真正求解一次；
- 求解本身不持有数据库写锁，结果由调用方在写事务里按输入指纹复核后再生效。

实现要点：
- 求解按取号 FIFO 串行（_queue），后来的重算排在前一轮之后；
- 相同输入（fingerprint）复用进行中的结果或最近一次结果，不重复求解；
- 等待中的领料 / 上报登记为 reader：当前求解结束后优先放行，
  不会被排队中的下一轮求解挡住。
"""

import collections
import threading


class PlanCoordinator:
    def __init__(self):
        self._cond = threading.Condition()
        self._solving = False
        self._readers_waiting = 0
        self._queue = collections.deque()
        self._next_ticket = 0
        self._inflight = {}
        self._cache = collections.OrderedDict()
        self._cache_limit = 16

    def wait_for_current_solve(self):
        """领料 / 上报入口：只等当前正在跑的一轮，不等排队中的重算。"""
        with self._cond:
            if not self._solving:
                return
            self._readers_waiting += 1
            try:
                while self._solving:
                    self._cond.wait()
            finally:
                self._readers_waiting -= 1
                self._cond.notify_all()

    def solve(self, key, solver, snapshot=lambda: key):
        """按 key 去重、按 FIFO 串行执行 solver()。

        缓存命中 / 去重命中时，用 snapshot() 再核对一次当前输入，
        输入其实变过就不复用旧结果（例如无解旧结果不能挡住补录新袋后的重算）。
        """
        with self._cond:
            entry = self._inflight.get(key)
            if entry is not None:
                while not entry["done"]:
                    self._cond.wait()
                if entry["error"] is not None:
                    raise entry["error"]
                return entry["result"]
            if key in self._cache:
                if self._cache[key][0] == snapshot():
                    return self._cache[key][1]

            entry = {"done": False, "result": None, "error": None}
            self._inflight[key] = entry
            ticket = self._next_ticket
            self._next_ticket += 1
            self._queue.append(ticket)
            try:
                # 队首 + 无求解在跑 + 已等待的领料/上报先走
                while not (self._queue and self._queue[0] == ticket
                           and not self._solving and self._readers_waiting == 0):
                    self._cond.wait()
                self._queue.popleft()
                self._solving = True
            except BaseException as exc:
                try:
                    self._queue.remove(ticket)
                except ValueError:
                    pass
                entry["error"] = exc
                entry["done"] = True
                self._inflight.pop(key, None)
                self._cond.notify_all()
                raise

        try:
            result = solver()
        except BaseException as exc:  # 让同 key 的等待者也看到失败
            with self._cond:
                self._solving = False
                entry["error"] = exc
                entry["done"] = True
                self._inflight.pop(key, None)
                self._cond.notify_all()
            raise

        with self._cond:
            self._solving = False
            entry["result"] = result
            entry["done"] = True
            self._inflight.pop(key, None)
            self._cache[key] = (key, result)
            while len(self._cache) > self._cache_limit:
                self._cache.popitem(last=False)
            self._cond.notify_all()
        return result


_COORDINATORS = {}
_COORDINATORS_LOCK = threading.Lock()


def get_coordinator(key):
    """同一数据库（同一进程内）共用一个协调器，跨应用实例也能去重。"""
    with _COORDINATORS_LOCK:
        coord = _COORDINATORS.get(key)
        if coord is None:
            coord = PlanCoordinator()
            _COORDINATORS[key] = coord
        return coord
