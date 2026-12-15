"""Audit log of one run: every source read, query, engine and model call, with tokens and cost."""

import json
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


class RunLog:
    def __init__(self, out: Path, command: str, run_id: str | None = None) -> None:
        self.run_id = run_id or f"archnfr-{datetime.now(UTC):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        self.path = out / "runs" / f"{self.run_id.replace(':', '_').replace('/', '_')}.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.tokens = 0
        self.cost = 0.0
        self.llm_calls = 0
        self.started = time.monotonic()
        self.write("run", command)

    def write(self, kind: str, name: str, **details: Any) -> None:
        row = {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "run_id": self.run_id,
            "kind": kind,
            "name": name,
            **details,
        }
        with self.path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    @contextmanager
    def tool(self, name: str, **details: Any) -> Iterator[dict[str, Any]]:
        """Record a tool call with its duration and outcome; the body may add result details."""
        start = time.monotonic()
        extra: dict[str, Any] = {}
        status = "ok"
        try:
            yield extra
        except Exception as exc:
            status = type(exc).__name__
            raise
        finally:
            ms = round((time.monotonic() - start) * 1000)
            self.write("tool", name, status=status, ms=ms, **details, **extra)

    def llm(self, purpose: str, alias: str, model: str, tokens_in: int, tokens_out: int, cost: float, ms: int) -> None:
        self.llm_calls += 1
        self.tokens += tokens_in + tokens_out
        self.cost += cost
        self.write(
            "llm", purpose, alias=alias, model=model, tokens_in=tokens_in, tokens_out=tokens_out, cost_usd=cost, ms=ms
        )

    def finish(self, **details: Any) -> dict[str, Any]:
        totals = {
            "seconds": round(time.monotonic() - self.started, 1),
            "llm_calls": self.llm_calls,
            "tokens": self.tokens,
            "cost_usd": round(self.cost, 4),
            **details,
        }
        self.write("finish", "run", **totals)
        return totals
