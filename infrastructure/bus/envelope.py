"""回流信封（004 刀 4）——target/kind/payload/seq 的 JSON 结构。"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Envelope:
    """回流信封：一次跨模块投递的原子单元。

    target: 接收模块名（"voice" / "feishu" / ...）
    kind:   动作类型（"speak" / "stop_tts" / "send_message" / ...）
    payload: 具体内容（dict，模块自定义）
    seq:    顺序号（对账用，同 target 单调递增）
    ts:     创建时间戳
    """

    target: str
    kind: str
    payload: dict[str, Any] = field(default_factory=dict)
    seq: int = 0
    ts: float = field(default_factory=time.time)

    def to_json(self) -> str:
        return json.dumps({
            "target": self.target,
            "kind": self.kind,
            "payload": self.payload,
            "seq": self.seq,
            "ts": self.ts,
        }, ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str) -> "Envelope":
        d = json.loads(raw)
        return cls(
            target=d["target"],
            kind=d["kind"],
            payload=d.get("payload") or {},
            seq=d.get("seq", 0),
            ts=d.get("ts", 0.0),
        )


def make_envelope(target: str, kind: str, payload: dict | None = None, seq: int = 0) -> Envelope:
    """构造信封的便捷函数。"""
    return Envelope(target=target, kind=kind, payload=payload or {}, seq=seq)


def parse_envelope(raw: str) -> Envelope:
    """解析信封（客户端 ACK / 服务端收包共用）。"""
    return Envelope.from_json(raw)
