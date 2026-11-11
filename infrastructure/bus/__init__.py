"""回流总线（004-lifecycle-single-executor 刀 4）。

FR-007：实例对外动作必须经回流总线到达持有对应出口的模块。

设计：
- **信封**：target/kind/payload/seq 的 JSON 信封——target 指定哪个模块
  （"voice"/"feishu"/...），kind 是动作类型（"speak"/"stop"/"send"），payload
  是具体内容，seq 是顺序号（对账用）。
- **Unix socket**：模块监听 var/run/bus/<target>.sock，客户端连发。音频/
  大 payload 可选旁路文件（seq 对应）。
- **seq 对账**：模块收到后按 seq 排序执行；客户端收到 ACK 才推进下一个
  seq——绝不重推（与转写队列同铁律）。

为什么不用 HTTP：语音场景首包 ~0.4s 基准（FR-007），unix socket 无 TCP
握手/端口竞争开销；且本机进程间通信不需要 HTTP 的语义开销。
"""
from infrastructure.bus.envelope import Envelope, make_envelope, parse_envelope
from infrastructure.bus.server import BusServer
from infrastructure.bus.client import BusClient

__all__ = ["Envelope", "make_envelope", "parse_envelope", "BusServer", "BusClient"]
