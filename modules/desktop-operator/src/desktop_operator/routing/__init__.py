"""订阅路由、发送队列、审计：谁的消息投给谁、谁提交的发送、发成没成。

三件东西都可以单独用，装配在 Operator 里：
- bindings.py：bindings.json，会话 → agent/session 的全匹配绑定；
- delivery.py：按绑定定向投递（没绑定就广播），每条目标各自记进度；
- ../queue/agents.py + send_queue.py：agent 名单/钥匙、单 worker 发送队列（同步/异步）；
- ../audit.py：audit.jsonl，一条链路一串记录。
"""
