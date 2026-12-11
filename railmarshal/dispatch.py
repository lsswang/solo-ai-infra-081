"""编组调车派单台。

输入
----
* 上游去重后的车列制动检查结论与车况流水版本号（每列车单独维护版本，
  版本单调递增；陈旧版本的回放照常放行、不改变裁决）；
* 本台维护的股道检修封锁表；
* 各作业区调车机车班组余量。

裁决优先级
----------
1. 最新车况制动异常        -> 扣车检修（HOLD_REPAIR）
2. 车列所在股道被封锁      -> 受阻待命（BLOCKED_TRACK）
3. 所在作业区班组名额耗尽  -> 待命（NO_CREW）
4. 其余                    -> 准予编发（DISPATCHED）

每次裁决都生成带编号的调车令，令内车皮数与裁决在签发瞬间锁死，后续
股道/班组/车况变化都不影响历史令，调单只能按编号只读翻查。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from threading import Lock


class Verdict(str, Enum):
    DISPATCHED = "DISPATCHED"          # 准予编发
    HOLD_REPAIR = "HOLD_REPAIR"        # 扣车检修（制动异常）
    BLOCKED_TRACK = "BLOCKED_TRACK"    # 股道封锁受阻
    NO_CREW = "NO_CREW"                # 班组名额耗尽，待命
    STALE_IGNORED = "STALE_IGNORED"    # 陈旧车况版本，未产生新令


@dataclass(frozen=True)
class DispatchOrder:
    order_id: int
    train_id: str
    cars: int
    track: str
    zone: str
    brake_ok: bool
    source_ver: int
    verdict: Verdict
    reason: str


class DispatchConsole:
    def __init__(self) -> None:
        self._track_locked: set[str] = set()
        self._crew_capacity: dict[str, int] = {}
        self._crew_used: dict[str, int] = {}
        # train_id -> 最新车况
        self._brake_ok: dict[str, bool] = {}
        self._brake_ver: dict[str, int] = {}
        self._orders: list[DispatchOrder] = []
        self._lock = Lock()

    # ------------------------------------------------------------------ #
    # 本台维护数据
    # ------------------------------------------------------------------ #
    def lock_track(self, track: str) -> None:
        with self._lock:
            self._track_locked.add(track)

    def unlock_track(self, track: str) -> None:
        with self._lock:
            self._track_locked.discard(track)

    def is_track_locked(self, track: str) -> bool:
        return track in self._track_locked

    def set_zone_capacity(self, zone: str, capacity: int) -> None:
        if capacity < 0:
            raise ValueError("班组容量不能为负")
        with self._lock:
            self._crew_capacity[zone] = capacity
            self._crew_used.setdefault(zone, 0)

    def crew_remaining(self, zone: str) -> int:
        with self._lock:
            return self._crew_capacity.get(zone, 0) - self._crew_used.get(zone, 0)

    # ------------------------------------------------------------------ #
    # 上游车况推送（去重后的车列制动检查结论 + 流水版本号）
    # ------------------------------------------------------------------ #
    def update_brake(self, train_id: str, brake_ok: bool, version: int) -> Verdict:
        with self._lock:
            current = self._brake_ver.get(train_id)
            if current is not None and version <= current:
                # 陈旧版本（含乱序回放）：照常放行，绝不用旧结论翻盘
                return Verdict.STALE_IGNORED
            self._brake_ver[train_id] = version
            self._brake_ok[train_id] = brake_ok
            return Verdict.STALE_IGNORED  # 车况更新本身不直接签发调车令

    def brake_status(self, train_id: str) -> tuple[bool, int | None]:
        ok = self._brake_ok.get(train_id, True)
        ver = self._brake_ver.get(train_id)
        return ok, ver

    # ------------------------------------------------------------------ #
    # 派单
    # ------------------------------------------------------------------ #
    def issue(
        self,
        train_id: str,
        cars: int,
        track: str,
        zone: str,
        version: int | None = None,
    ) -> DispatchOrder:
        """对一趟编组列车逐项检验并签发调车令。

        ``version`` 为车列当前持有的车况版本；若上游已有更新版本而本次
        派单基于旧版本，按陈旧版本处理——车况安稳面不受旧报文翻盘。
        """
        if cars < 0:
            raise ValueError("车皮数不能为负")
        with self._lock:
            latest_ver = self._brake_ver.get(train_id)
            brake_ok = self._brake_ok.get(train_id, True)

            stale = (
                latest_ver is not None
                and version is not None
                and version < latest_ver
            )

            if stale:
                verdict, reason = Verdict.STALE_IGNORED, "车况版本陈旧，按最新安稳车况放行评估"
            elif not brake_ok:
                verdict, reason = Verdict.HOLD_REPAIR, "风压制动异常，扣车检修"
            elif track in self._track_locked:
                verdict, reason = Verdict.BLOCKED_TRACK, f"股道 {track} 检修封锁"
            elif self._crew_capacity.get(zone, 0) - self._crew_used.get(zone, 0) <= 0:
                verdict, reason = Verdict.NO_CREW, f"作业区 {zone} 调车班组名额耗尽"
            else:
                verdict, reason = Verdict.DISPATCHED, "准予编发"

            order = DispatchOrder(
                order_id=len(self._orders) + 1,
                train_id=train_id,
                cars=cars,
                track=track,
                zone=zone,
                brake_ok=brake_ok,
                source_ver=latest_ver if latest_ver is not None else -1,
                verdict=verdict,
                reason=reason,
            )
            self._orders.append(order)

            # 仅实际编发才占用一个班组名额；扣车/受阻/待命不占名额
            if verdict == Verdict.DISPATCHED:
                self._crew_used[zone] = self._crew_used.get(zone, 0) + 1
            return order

    # ------------------------------------------------------------------ #
    # 历史调车令只读翻查
    # ------------------------------------------------------------------ #
    def get_order(self, order_id: int) -> DispatchOrder | None:
        if 1 <= order_id <= len(self._orders):
            return self._orders[order_id - 1]
        return None

    def list_orders(self) -> tuple[DispatchOrder, ...]:
        return tuple(self._orders)

    @property
    def order_count(self) -> int:
        return len(self._orders)
