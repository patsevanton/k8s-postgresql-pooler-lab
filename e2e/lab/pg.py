"""Разбор ответов PostgreSQL и проверки ролей/репликации."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping


@dataclass(frozen=True)
class Replica:
    client_addr: str | None
    state: str
    sync_state: str
    replay_lag_s: float | None
    application_name: str | None = None

    @property
    def streaming(self) -> bool:
        return self.state == "streaming"

    @property
    def synchronous(self) -> bool:
        # В PostgreSQL 18 при кворумной репликации sync_state бывает quorum.
        return self.sync_state in {"sync", "quorum"}


@dataclass(frozen=True)
class ReplicationHealth:
    in_recovery: bool
    synchronous_standby_names: str
    synchronous_commit: str
    wal_level: str
    replicas: tuple[Replica, ...]

    @property
    def streaming(self) -> int:
        return sum(1 for replica in self.replicas if replica.streaming)

    @property
    def synchronous(self) -> int:
        return sum(1 for replica in self.replicas if replica.synchronous)

    @property
    def primary(self) -> bool:
        return not self.in_recovery

    def to_dict(self) -> dict:
        return {
            "in_recovery": self.in_recovery,
            "synchronous_standby_names": self.synchronous_standby_names,
            "synchronous_commit": self.synchronous_commit,
            "wal_level": self.wal_level,
            "streaming_replicas": self.streaming,
            "synchronous_replicas": self.synchronous,
            "replicas": [
                {
                    "client_addr": replica.client_addr,
                    "application_name": replica.application_name,
                    "state": replica.state,
                    "sync_state": replica.sync_state,
                    "replay_lag_s": replica.replay_lag_s,
                }
                for replica in self.replicas
            ],
        }


HEALTH_SQL = """
SELECT CAST(json_build_object(
    'in_recovery', pg_is_in_recovery(),
    'synchronous_standby_names', current_setting('synchronous_standby_names'),
    'synchronous_commit', current_setting('synchronous_commit'),
    'wal_level', current_setting('wal_level'),
    'replicas', COALESCE((
        SELECT json_agg(json_build_object(
            'client_addr', client_addr,
            'application_name', application_name,
            'state', state,
            'sync_state', sync_state,
            'replay_lag_s', EXTRACT(EPOCH FROM replay_lag)
        ))
        FROM pg_stat_replication
    ), CAST('[]' AS json))
) AS text)
""".strip()


LAG_SQL = """
SELECT CAST(json_build_object(
    'max_write_lag_s', MAX(EXTRACT(EPOCH FROM write_lag)),
    'max_flush_lag_s', MAX(EXTRACT(EPOCH FROM flush_lag)),
    'max_replay_lag_s', MAX(EXTRACT(EPOCH FROM replay_lag)),
    'streaming', COUNT(*) FILTER (WHERE state = 'streaming'),
    'synchronous', COUNT(*) FILTER (WHERE sync_state IN ('sync', 'quorum'))
) AS text)
FROM pg_stat_replication
""".strip()


def replication_lag(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Снимок лага репликации под нагрузкой.

    `None` в lag-полях означает, что реплика ещё не догнала primary или
    `pg_stat_replication` пуст: это не ноль, а отсутствие измерения.
    """

    def number(name: str) -> float | None:
        value = payload.get(name)
        return None if value is None else float(value)

    return {
        "max_write_lag_s": number("max_write_lag_s"),
        "max_flush_lag_s": number("max_flush_lag_s"),
        "max_replay_lag_s": number("max_replay_lag_s"),
        "streaming": int(payload.get("streaming") or 0),
        "synchronous": int(payload.get("synchronous") or 0),
    }


def replication_health(payload: Mapping[str, Any]) -> ReplicationHealth:
    replicas = tuple(
        Replica(
            client_addr=item.get("client_addr"),
            state=item.get("state") or "unknown",
            sync_state=item.get("sync_state") or "unknown",
            replay_lag_s=item.get("replay_lag_s"),
            application_name=item.get("application_name"),
        )
        for item in payload.get("replicas", [])
    )
    return ReplicationHealth(
        in_recovery=bool(payload.get("in_recovery")),
        synchronous_standby_names=payload.get("synchronous_standby_names") or "",
        synchronous_commit=payload.get("synchronous_commit") or "",
        wal_level=payload.get("wal_level") or "",
        replicas=replicas,
    )


def writable_pods(states: Mapping[str, bool | None]) -> list[str]:
    """Поды, которые точно принимают запись.

    `None` — под недоступен или уже не существует (например, старый primary
    после fencing). Такой под не считается пишущим.
    """

    return sorted(pod for pod, in_recovery in states.items() if in_recovery is False)


def split_brain(states: Mapping[str, bool | None]) -> list[str]:
    """Возвращает список пишущих подов, если их больше одного."""

    writable = writable_pods(states)
    return writable if len(writable) > 1 else []


def zone_spread(zones: Iterable[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for zone in zones:
        counts[zone] = counts.get(zone, 0) + 1
    return dict(sorted(counts.items()))


def is_synchronous(names: str) -> bool:
    """Включена ли синхронная репликация по значению GUC."""

    return bool(names.strip())


def parse_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"t", "true", "1", "on", "yes"}:
        return True
    if text in {"f", "false", "0", "off", "no"}:
        return False
    return None
