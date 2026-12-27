"""语音未回复连击（2026-12-26 zhp）：对话档里连续多少条语音事件，本端一条都没回。

他要的不是「几条不点名就自动待机」——那是 rest_mode.listen_downgrade_due，
机器替她降档；这次是把事实告诉她、降不降由她自己定：
「连续 N 条语音转写消息进来、但本端 agent 一条都没有对外发出过消息」→ 发一条
提醒事件进唤醒上下文，她自判：转聆听 set_silent_period(listen=true) / 转待机
set_silent_period(listen=false) / 继续听着不动。N 缺省 5（他明确「不是 3 条，
是 5 条」，见 settings.UNANSWERED_REMINDER_N）。

判据只有一条——这段时间里本端有没有**发出过消息**（send_message 成功，
基座唯一的对外表达通道）。不读人格、不认名字、不看是谁说的：通用机制，
不为哪个实例写死。

计数只在对话档里长（聆听/待机里的话不投递，谈不上「进来」），客户语音
会话不数（customer_id 非空=外部业务语音：对面每句都冲本端来，没有「要不要
降档」这回事）。归零只有两种：本端发过消息、进过闲置档。到线提醒后不清零
——接着数，再次提醒指数退避：第一次在第 N 条，之后每次提醒完等待翻倍
（2N、4N…），封顶 settings.UNANSWERED_REMINDER_MAX_GAP_UTTS=20（zhp
2026-12-26「最多到 20 条」）。N=5 → 第 5、15、35、55、75 条提醒：她选了
「继续听着」，隔 5 条再问一遍是催她；但一直没人搭话也得再给机会。提醒报的
始终是真实的连击数。

提醒发了不等于她看过了。连击记着「已发出、还没被看走」的那一条
（reminder_event_id）：归零时把它收回（她刚回完话，再被叫醒看到「一条都没
回」是假警报——照着选了转待机就把刚聊上的对话晾了）；新提醒到线时旧的那条
还没被看走就被取代（她忙了很久，5/15/35 堆成三句不如一句「已 35 条」）。
所以同一连击在途的提醒至多一条。

纯逻辑：不碰会话、不读配置、不发事件。接线在会话适配器（web_voice）：
  ① 语音事件送达实例 → Streak.note_delivered + Streak.take_due，到线经
     voice_router 发提醒事件
  ② 本端发出消息（hub.notify_agent_outbound）/ enter_silent_period → reset，
     交回的在途提醒经 voice_router.withdraw_unanswered_reminder 收回
给模型看的字在 config/event_types.yaml 的 voice_unanswered 模板里。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Streak:
    """连续未回复的语音事件数。一个语音会话一份。"""

    count: int = 0  # 连击条数
    first_at: float = 0.0  # 本连击第一条送达的时刻（epoch 秒；0=还没有）
    reminder_event_id: int = 0  # 本连击已发出、还没被看走的提醒事件（0=没有）
    next_due: int = 0  # 下一次提醒落在第几条（0=还没排）
    gap: int = 0  # 上次提醒时排定的等待条数（每次翻倍，封顶）

    def note_delivered(self, now: float) -> None:
        """一条语音事件送达实例。"""
        if self.count == 0:
            self.first_at = now
        self.count += 1

    def take_due(self, threshold: int, max_gap: int) -> bool:
        """到没到下一次提醒；到了就顺势排好下一次（指数退避）。

        第一次在第 threshold 条；之后每提醒一次，等待翻倍（2N、4N…），封顶
        max_gap、且不少于 threshold——她定的是「最多到 20 条」：N=5 时落在
        第 5、15、35、55、75 条。max_gap≤0 = 不退避（每满 N 条一次）。
        threshold≤0 = 关。到线不清零：count 照常涨，提醒报的是真实连击数。
        """
        if threshold <= 0 or self.count <= 0:
            return False
        if self.next_due <= 0:
            self.next_due, self.gap = threshold, threshold
        if self.count < self.next_due:
            return False
        self.gap = max(threshold, min(self.gap * 2, max_gap))
        self.next_due = self.count + self.gap
        return True

    def reset(self) -> int:
        """本端发出过消息 / 进了闲置档 → 归零（提醒节奏也从头排）。

        返回归零前在途的提醒事件 id（0=没有）——调用方拿它去收回：提醒说的
        「一条都没回」从这一刻起不成立了。
        """
        pending = self.reminder_event_id
        self.count = 0
        self.first_at = 0.0
        self.reminder_event_id = 0
        self.next_due = 0
        self.gap = 0
        return pending


def reminder_n(perception_cfg: dict | None, default: int) -> int:
    """实例 app.yaml ``perception.unanswered_reminder_n``：没配 / 写的不是非负
    整数 → default（0 是合法值=关）。"""
    node = (
        perception_cfg.get("unanswered_reminder_n")
        if isinstance(perception_cfg, dict)
        else None
    )
    if isinstance(node, bool) or not isinstance(node, int) or node < 0:
        return default
    return node
