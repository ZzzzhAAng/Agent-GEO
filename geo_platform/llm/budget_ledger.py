"""跨进程可恢复的模型调用预算台账。

SQLite 事务在请求发送前持久化预留，在收到结果后按实际用量结算。进程中断
留下的预留仍占用额度并单独报告，避免恢复后漏计或重复结算。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from threading import RLock
from typing import Iterator

from geo_platform.core import BudgetLimits

from .usage_tracker import BudgetExceeded


SCHEMA_VERSION = "budget-ledger-v1"


class BudgetLedgerError(RuntimeError):
    """预算台账操作失败。"""


class BudgetLedgerConflict(BudgetLedgerError):
    """台账属于其他运行、预算或指纹，或出现冲突结算。"""


class BudgetLedgerCorrupt(BudgetLedgerError):
    """台账无法读取或结构损坏。"""


@dataclass(frozen=True)
class LedgerOperation:
    key: str
    attempt: int


_CURRENT_OPERATION: ContextVar[LedgerOperation | None] = ContextVar(
    "agentgeo_budget_operation", default=None
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _decimal(value: str | Decimal | None) -> Decimal:
    return Decimal(str(value)) if value is not None else Decimal("0")


@dataclass(frozen=True)
class LedgerBudgetSnapshot:
    """兼容 BudgetSnapshot 的字段，并单列无法对账的预留。"""

    rounds_used: int
    max_rounds: int
    tool_calls_used: int
    max_tool_calls: int
    model_calls_used: int
    max_model_calls: int
    tokens_used: int
    max_tokens: int
    cost_used_cny: Decimal
    max_cost_cny: Decimal | None
    tokens_reconciled: int = 0
    tokens_unreconciled: int = 0
    cost_reconciled_cny: Decimal = Decimal("0")
    cost_unreconciled_cny: Decimal = Decimal("0")
    outstanding_reservations: int = 0
    estimated_settlements: int = 0


class LedgerModelCallReservation:
    """以持久化调用主键结算，重复写入相同结果幂等。"""

    def __init__(
        self,
        ledger: "BudgetLedger",
        *,
        call_id: int,
        reserved_tokens: int,
        reserved_cost: Decimal,
    ):
        self._ledger = ledger
        self.call_id = call_id
        self._reserved_tokens = reserved_tokens
        self._reserved_cost = reserved_cost

    @property
    def reserved_tokens(self) -> int:
        return self._reserved_tokens

    @property
    def reserved_cost(self) -> Decimal:
        return self._reserved_cost

    def settle(
        self,
        *,
        tokens: int | None = None,
        cost_cny: Decimal | None = None,
    ) -> None:
        self._ledger.settle_call(
            self.call_id,
            tokens=tokens,
            cost_cny=cost_cny,
        )


class BudgetLedger:
    """同一运行、预算和指纹共享的唯一 SQLite 账本。"""

    def __init__(
        self,
        path: Path | str,
        *,
        run_id: str,
        limits: BudgetLimits,
        fingerprint: str = "",
    ):
        if not run_id:
            raise ValueError("run_id 不能为空")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id
        self.limits = limits
        self.fingerprint = fingerprint
        self._lock = RLock()
        try:
            self._connection = sqlite3.connect(
                str(self.path),
                timeout=30,
                check_same_thread=False,
                isolation_level=None,
            )
            self._connection.row_factory = sqlite3.Row
            self._connection.execute("PRAGMA busy_timeout=30000")
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._connection.execute("PRAGMA synchronous=FULL")
            self._connection.execute("PRAGMA foreign_keys=ON")
            self._initialize()
        except sqlite3.DatabaseError as exc:
            raise BudgetLedgerCorrupt(
                f"无法读取预算台账 {self.path}: {type(exc).__name__}: {exc}"
            ) from exc

    def _initialize(self) -> None:
        with self._lock:
            connection = self._connection
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    schema_version TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    limits_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS counters (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    rounds_used INTEGER NOT NULL CHECK (rounds_used >= 0),
                    tool_calls_used INTEGER NOT NULL CHECK (tool_calls_used >= 0)
                );
                CREATE TABLE IF NOT EXISTS calls (
                    call_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    operation_key TEXT NOT NULL,
                    operation_attempt INTEGER NOT NULL CHECK (operation_attempt >= 1),
                    call_seq INTEGER NOT NULL CHECK (call_seq >= 1),
                    reserved_tokens INTEGER NOT NULL CHECK (reserved_tokens >= 0),
                    reserved_cost TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (
                        state IN ('reserved', 'settled', 'estimated', 'released')
                    ),
                    actual_tokens INTEGER CHECK (
                        actual_tokens IS NULL OR actual_tokens >= 0
                    ),
                    actual_cost TEXT,
                    tokens_reconciled INTEGER NOT NULL DEFAULT 0
                        CHECK (tokens_reconciled IN (0, 1)),
                    cost_reconciled INTEGER NOT NULL DEFAULT 0
                        CHECK (cost_reconciled IN (0, 1)),
                    created_at TEXT NOT NULL,
                    settled_at TEXT,
                    UNIQUE (run_id, operation_key, operation_attempt, call_seq)
                );
                """
            )
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT * FROM meta WHERE id = 1"
                ).fetchone()
                limits_json = self.limits.model_dump_json()
                if row is None:
                    connection.execute(
                        "INSERT INTO meta "
                        "(id, schema_version, run_id, fingerprint, limits_json, created_at) "
                        "VALUES (1, ?, ?, ?, ?, ?)",
                        (
                            SCHEMA_VERSION,
                            self.run_id,
                            self.fingerprint,
                            limits_json,
                            _now(),
                        ),
                    )
                    connection.execute(
                        "INSERT OR IGNORE INTO counters "
                        "(id, rounds_used, tool_calls_used) VALUES (1, 0, 0)"
                    )
                else:
                    if row["schema_version"] != SCHEMA_VERSION:
                        raise BudgetLedgerConflict("预算台账版本不兼容")
                    if row["run_id"] != self.run_id:
                        raise BudgetLedgerConflict(
                            "预算台账属于其他运行：" + row["run_id"]
                        )
                    if row["fingerprint"] != self.fingerprint:
                        raise BudgetLedgerConflict("预算台账的任务指纹不一致")
                    if row["limits_json"] != limits_json:
                        raise BudgetLedgerConflict("预算台账的预算上限不一致")
                counters = connection.execute(
                    "SELECT 1 FROM counters WHERE id = 1"
                ).fetchone()
                if counters is None:
                    connection.execute(
                        "INSERT INTO counters "
                        "(id, rounds_used, tool_calls_used) VALUES (1, 0, 0)"
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def _rows(self) -> list[sqlite3.Row]:
        return list(
            self._connection.execute(
                "SELECT * FROM calls WHERE run_id = ? ORDER BY call_id",
                (self.run_id,),
            )
        )

    def _counters(self) -> sqlite3.Row:
        row = self._connection.execute(
            "SELECT rounds_used, tool_calls_used FROM counters WHERE id = 1"
        ).fetchone()
        if row is None:
            raise BudgetLedgerCorrupt("预算台账缺少计数器")
        return row

    def _used_totals(
        self, rows: list[sqlite3.Row] | None = None
    ) -> tuple[int, Decimal, int, int, Decimal, Decimal]:
        rows = self._rows() if rows is None else rows
        tokens = 0
        cost = Decimal("0")
        tokens_reconciled = 0
        tokens_unreconciled = 0
        cost_reconciled = Decimal("0")
        cost_unreconciled = Decimal("0")
        for row in rows:
            effective_tokens = (
                row["actual_tokens"]
                if row["actual_tokens"] is not None
                else row["reserved_tokens"]
            )
            effective_cost = _decimal(
                row["actual_cost"]
                if row["actual_cost"] is not None
                else row["reserved_cost"]
            )
            tokens += effective_tokens
            cost += effective_cost
            if row["tokens_reconciled"]:
                tokens_reconciled += effective_tokens
            else:
                tokens_unreconciled += effective_tokens
            if row["cost_reconciled"]:
                cost_reconciled += effective_cost
            else:
                cost_unreconciled += effective_cost
        return (
            tokens,
            cost,
            tokens_reconciled,
            tokens_unreconciled,
            cost_reconciled,
            cost_unreconciled,
        )

    def consume_round(self) -> None:
        with self._lock:
            connection = self._connection
            connection.execute("BEGIN IMMEDIATE")
            try:
                used = self._counters()["rounds_used"]
                requested = used + 1
                if requested > self.limits.max_rounds:
                    raise BudgetExceeded(
                        "rounds", self.limits.max_rounds, requested, used
                    )
                connection.execute(
                    "UPDATE counters SET rounds_used = ? WHERE id = 1",
                    (requested,),
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def consume_tool_call(self) -> None:
        with self._lock:
            connection = self._connection
            connection.execute("BEGIN IMMEDIATE")
            try:
                used = self._counters()["tool_calls_used"]
                requested = used + 1
                if requested > self.limits.max_tool_calls:
                    raise BudgetExceeded(
                        "tool_calls", self.limits.max_tool_calls, requested, used
                    )
                connection.execute(
                    "UPDATE counters SET tool_calls_used = ? WHERE id = 1",
                    (requested,),
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def next_attempt(self, operation_key: str) -> int:
        if not operation_key:
            raise ValueError("operation_key 不能为空")
        with self._lock:
            row = self._connection.execute(
                "SELECT COALESCE(MAX(operation_attempt), 0) AS attempt "
                "FROM calls WHERE run_id = ? AND operation_key = ?",
                (self.run_id, operation_key),
            ).fetchone()
            return int(row["attempt"]) + 1

    def operation_call_count(self, operation_key: str) -> int:
        with self._lock:
            row = self._connection.execute(
                "SELECT COUNT(*) AS count FROM calls "
                "WHERE run_id = ? AND operation_key = ?",
                (self.run_id, operation_key),
            ).fetchone()
            return int(row["count"])

    @contextmanager
    def operation(
        self, operation_key: str, *, attempt: int | None = None
    ) -> Iterator[LedgerOperation]:
        if not operation_key:
            raise ValueError("operation_key 不能为空")
        resolved_attempt = (
            self.next_attempt(operation_key) if attempt is None else attempt
        )
        if resolved_attempt < 1:
            raise ValueError("operation attempt 必须至少为 1")
        operation = LedgerOperation(operation_key, resolved_attempt)
        token = _CURRENT_OPERATION.set(operation)
        try:
            yield operation
        finally:
            _CURRENT_OPERATION.reset(token)

    def reserve_model_call(
        self,
        estimated_tokens: int,
        estimated_cost_cny: Decimal | None = None,
    ) -> LedgerModelCallReservation:
        if estimated_tokens < 0:
            raise ValueError("预估 Token 不能为负数")
        if estimated_cost_cny is not None and estimated_cost_cny < 0:
            raise ValueError("预估费用不能为负数")
        if self.limits.max_cost_cny is not None and estimated_cost_cny is None:
            raise ValueError("任务设置了金额上限，但模型未配置价格")
        operation = _CURRENT_OPERATION.get() or LedgerOperation("__unscoped__", 1)
        reserved_cost = estimated_cost_cny or Decimal("0")
        with self._lock:
            connection = self._connection
            connection.execute("BEGIN IMMEDIATE")
            try:
                rows = self._rows()
                used_calls = len(rows)
                used_tokens, used_cost, *_ = self._used_totals(rows)
                requested_calls = used_calls + 1
                if requested_calls > self.limits.max_model_calls:
                    raise BudgetExceeded(
                        "model_calls",
                        self.limits.max_model_calls,
                        requested_calls,
                        used_calls,
                    )
                requested_tokens = used_tokens + estimated_tokens
                if requested_tokens > self.limits.max_tokens:
                    raise BudgetExceeded(
                        "tokens",
                        self.limits.max_tokens,
                        requested_tokens,
                        used_tokens,
                    )
                requested_cost = used_cost + reserved_cost
                if (
                    self.limits.max_cost_cny is not None
                    and requested_cost > self.limits.max_cost_cny
                ):
                    raise BudgetExceeded(
                        "cost_cny",
                        self.limits.max_cost_cny,
                        requested_cost,
                        used_cost,
                    )
                seq_row = connection.execute(
                    "SELECT COALESCE(MAX(call_seq), 0) AS seq FROM calls "
                    "WHERE run_id = ? AND operation_key = ? "
                    "AND operation_attempt = ?",
                    (self.run_id, operation.key, operation.attempt),
                ).fetchone()
                call_seq = int(seq_row["seq"]) + 1
                cursor = connection.execute(
                    "INSERT INTO calls "
                    "(run_id, operation_key, operation_attempt, call_seq, "
                    " reserved_tokens, reserved_cost, state, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'reserved', ?)",
                    (
                        self.run_id,
                        operation.key,
                        operation.attempt,
                        call_seq,
                        estimated_tokens,
                        str(reserved_cost),
                        _now(),
                    ),
                )
                call_id = int(cursor.lastrowid)
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
            return LedgerModelCallReservation(
                self,
                call_id=call_id,
                reserved_tokens=estimated_tokens,
                reserved_cost=reserved_cost,
            )

    @staticmethod
    def _terminal_state(
        tokens_reconciled: bool,
        cost_reconciled: bool,
        actual_tokens: int,
        actual_cost: Decimal,
    ) -> str:
        if actual_tokens == 0 and actual_cost == 0:
            return "released"
        if tokens_reconciled and cost_reconciled:
            return "settled"
        return "estimated"

    def settle_call(
        self,
        call_id: int,
        *,
        tokens: int | None = None,
        cost_cny: Decimal | None = None,
    ) -> None:
        if tokens is not None and int(tokens) < 0:
            raise ValueError("Token 用量不能为负数")
        if cost_cny is not None and Decimal(str(cost_cny)) < 0:
            raise ValueError("费用不能为负数")
        with self._lock:
            connection = self._connection
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT * FROM calls WHERE call_id = ? AND run_id = ?",
                    (call_id, self.run_id),
                ).fetchone()
                if row is None:
                    raise BudgetLedgerConflict(f"台账中不存在调用 {call_id}")
                requested_tokens = (
                    int(tokens)
                    if tokens is not None
                    else int(row["reserved_tokens"])
                )
                requested_cost = (
                    Decimal(str(cost_cny))
                    if cost_cny is not None
                    else _decimal(row["reserved_cost"])
                )
                tokens_known = 1 if tokens is not None else 0
                cost_known = 1 if cost_cny is not None else 0
                if (
                    cost_cny is None
                    and _decimal(row["reserved_cost"]) == Decimal("0")
                ):
                    # 未配置价格的任务只报告 Token；零费用不是未对账金额。
                    cost_known = 1
                if row["actual_tokens"] is not None:
                    if (
                        int(row["actual_tokens"]) != requested_tokens
                        or _decimal(row["actual_cost"]) != requested_cost
                    ):
                        raise BudgetLedgerConflict(
                            "同一调用出现冲突结算，拒绝重复计费或改写用量"
                        )
                    tokens_known = max(tokens_known, int(row["tokens_reconciled"]))
                    cost_known = max(cost_known, int(row["cost_reconciled"]))
                state = self._terminal_state(
                    bool(tokens_known), bool(cost_known), requested_tokens, requested_cost
                )
                connection.execute(
                    "UPDATE calls SET actual_tokens = ?, actual_cost = ?, "
                    "tokens_reconciled = ?, cost_reconciled = ?, state = ?, "
                    "settled_at = COALESCE(settled_at, ?) WHERE call_id = ?",
                    (
                        requested_tokens,
                        str(requested_cost),
                        tokens_known,
                        cost_known,
                        state,
                        _now(),
                        call_id,
                    ),
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def import_settled_call(
        self,
        *,
        operation_key: str,
        attempt: int = 1,
        call_seq: int = 1,
        tokens: int,
        cost_cny: Decimal | None = None,
        role: str | None = None,
    ) -> int:
        """导入已经确认的历史用量，拒绝冲突的重复导入。"""
        if not operation_key:
            raise ValueError("operation_key 不能为空")
        if tokens is None or int(tokens) < 0:
            raise ValueError("导入的 Token 用量必须为非负整数")
        if attempt < 1 or call_seq < 1:
            raise ValueError("尝试序号和调用序号必须至少为 1")
        cost = Decimal(str(cost_cny)) if cost_cny is not None else Decimal("0")
        with self._lock:
            connection = self._connection
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = connection.execute(
                    "SELECT * FROM calls WHERE run_id = ? AND operation_key = ? "
                    "AND operation_attempt = ? AND call_seq = ?",
                    (self.run_id, operation_key, attempt, call_seq),
                ).fetchone()
                if existing is not None:
                    if (
                        existing["actual_tokens"] == int(tokens)
                        and _decimal(existing["actual_cost"]) == cost
                    ):
                        connection.execute("COMMIT")
                        return int(existing["call_id"])
                    raise BudgetLedgerConflict(
                        "导入记录与已存在用量冲突："
                        f"{operation_key}/{attempt}/{call_seq}"
                    )
                rows = self._rows()
                used_calls = len(rows)
                used_tokens, used_cost, *_ = self._used_totals(rows)
                if used_calls + 1 > self.limits.max_model_calls:
                    raise BudgetExceeded(
                        "model_calls",
                        self.limits.max_model_calls,
                        used_calls + 1,
                        used_calls,
                    )
                if used_tokens + int(tokens) > self.limits.max_tokens:
                    raise BudgetExceeded(
                        "tokens",
                        self.limits.max_tokens,
                        used_tokens + int(tokens),
                        used_tokens,
                    )
                if (
                    self.limits.max_cost_cny is not None
                    and used_cost + cost > self.limits.max_cost_cny
                ):
                    raise BudgetExceeded(
                        "cost_cny",
                        self.limits.max_cost_cny,
                        used_cost + cost,
                        used_cost,
                    )
                timestamp = _now()
                state = self._terminal_state(True, True, int(tokens), cost)
                cursor = connection.execute(
                    "INSERT INTO calls "
                    "(run_id, operation_key, operation_attempt, call_seq, "
                    " reserved_tokens, reserved_cost, state, actual_tokens, "
                    " actual_cost, tokens_reconciled, cost_reconciled, "
                    " created_at, settled_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, ?, ?)",
                    (
                        self.run_id,
                        operation_key,
                        attempt,
                        call_seq,
                        int(tokens),
                        str(cost),
                        state,
                        int(tokens),
                        str(cost),
                        timestamp,
                        timestamp,
                    ),
                )
                connection.execute("COMMIT")
                return int(cursor.lastrowid)
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def snapshot(self) -> LedgerBudgetSnapshot:
        with self._lock:
            rows = self._rows()
            (
                tokens,
                cost,
                tokens_reconciled,
                tokens_unreconciled,
                cost_reconciled,
                cost_unreconciled,
            ) = self._used_totals(rows)
            counters = self._counters()
            return LedgerBudgetSnapshot(
                rounds_used=int(counters["rounds_used"]),
                max_rounds=self.limits.max_rounds,
                tool_calls_used=int(counters["tool_calls_used"]),
                max_tool_calls=self.limits.max_tool_calls,
                model_calls_used=len(rows),
                max_model_calls=self.limits.max_model_calls,
                tokens_used=tokens,
                max_tokens=self.limits.max_tokens,
                cost_used_cny=cost,
                max_cost_cny=self.limits.max_cost_cny,
                tokens_reconciled=tokens_reconciled,
                tokens_unreconciled=tokens_unreconciled,
                cost_reconciled_cny=cost_reconciled,
                cost_unreconciled_cny=cost_unreconciled,
                outstanding_reservations=sum(
                    row["state"] == "reserved" for row in rows
                ),
                estimated_settlements=sum(
                    row["state"] == "estimated" for row in rows
                ),
            )

    def records(self) -> list[dict]:
        """返回可审计的调用台账副本。"""
        with self._lock:
            return [
                {
                    **(dict(row)),
                    "reserved_cost": str(_decimal(row["reserved_cost"])),
                    "actual_cost": (
                        str(_decimal(row["actual_cost"]))
                        if row["actual_cost"] is not None
                        else None
                    ),
                }
                for row in self._rows()
            ]
