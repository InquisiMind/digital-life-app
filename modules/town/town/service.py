"""用例编排：draft / init / tick / 工具 / 用户动作 / 控制与生命周期。

原则：世界内核（world/）是纯函数，这里只做「取状态 → 调内核 → 存回去 →
排队投递」。居民实例的身份映射在 store（iid→rid），工具调用者身份来自
X-DL-Instance 头（FR-046），模型不可伪造。
"""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any

import town.config as config
import town.spec.loader as loader
import town.world.clock as clock
import town.world.events as events
import town.world.machine as machine
import town.world.needs as needs
import town.world.rules as rules
import town.world.speech as speech
import town.world.state as state
from town.engine import gateway, provision, prompts

logger = logging.getLogger("town.service")

USER_RID = "user"


class TownError(RuntimeError):
    """可向用户/模型解释的业务失败。"""


class TownService:
    def __init__(self, store):
        self.store = store

    # ── 状态存取 ──

    def spec_text(self) -> str:
        return self.store.kv_get("spec_text") or ""

    def spec(self) -> dict | None:
        text = self.spec_text()
        if not text:
            return None
        spec, _errors = loader.validate_text(text)
        return spec

    def locations(self) -> dict[str, dict]:
        spec = self.spec() or {}
        return {loc["id"]: loc for loc in spec.get("locations") or []}

    def world(self) -> dict:
        return self.store.kv_get("world") or {}

    def clock_state(self) -> dict:
        return self.store.kv_get("clock") or {}

    def _save_world(self, world: dict) -> None:
        self.store.kv_set("world", world)

    def _locations_or_raise(self) -> dict[str, dict]:
        locs = self.locations()
        if not locs:
            raise TownError("世界尚未初始化——先 init")
        return locs

    # ── US1：一句话定义世界 ──

    def draft(self, sentence: str, resident_count: int) -> dict:
        from town import generate

        spec, errors = generate.generate(sentence, resident_count)
        if spec is None:
            return {"ok": False, "errors": errors}
        text = loader.save_spec(_dump_yaml(spec), config.data_dir(), spec.get("id"))
        self.store.kv_set("spec_text", _dump_yaml(spec))   # 采用为当前规格
        return {"ok": True, "spec_id": spec.get("id"), "path": str(text),
                "residents": [r["name"] for r in spec.get("residents") or []]}

    def adopt_spec_file(self, spec_id: str) -> dict:
        """采用规格文件为当前规格（FR-006：手改后按改后内容执行）。"""
        spec, errors = loader.load_spec(config.data_dir(), spec_id)
        if spec is None:
            raise TownError(f"规格不可用：{errors}")
        self.store.kv_set("spec_text", _dump_yaml(spec))
        return {"ok": True, "spec_id": spec_id}

    def load_builtin(self) -> dict:
        """直接采用内置世界（不需要模型凭据）。"""
        spec, errors = loader.load_builtin("xiwang")
        if spec is None:
            raise TownError(f"内置世界损坏：{errors}")
        path = loader.save_spec(_dump_yaml(spec), config.data_dir(), spec["id"])
        self.store.kv_set("spec_text", _dump_yaml(spec))
        return {"ok": True, "spec_id": spec["id"], "path": str(path)}

    # ── US2：初始化（原子，FR-007/008） ──

    def init_world(self, builder_iid: str, run_id: str | None = None) -> dict:
        spec = self.spec()
        if spec is None:
            raise TownError("还没有世界规格——先 draft 一句话生成，或 load_builtin 采用内置世界")
        self._guard_no_running()
        # 建镇者的密钥会复制给每个居民——占位符/缺失 = 全镇哑巴，init 时就拒绝
        key = provision._read_builder_key(builder_iid)
        if not key or key.startswith("你的"):
            raise TownError(
                f"建镇助手（{builder_iid[:8]}…）的模型密钥未配置（secrets.env 的 "
                "LLM_API_KEY 是占位符）——居民会全部哑掉。先给建镇助手配好密钥再 init。")
        run_id = run_id or uuid.uuid4().hex[:12]
        created: list[str] = []
        try:
            for spec_res in spec.get("residents") or []:
                persona = prompts.persona_md(spec, spec_res, spec.get("name", ""))
                l4 = prompts.l4_md(spec, spec_res, spec.get("name", ""))
                iid = provision.create_instance(
                    spec_res.get("name", spec_res["id"]), spec_res.get("role", ""),
                    builder_iid, persona, l4, run_id, spec_res["id"])
                created.append(iid)
        except Exception:
            # FR-008 原子性：任一失败，已创建的本镇实例整体回滚
            for iid in created:
                try:
                    provision.delete_instance(iid)
                except Exception:  # noqa: BLE001 — 回滚尽力而为，残留由下次 init 清理
                    logger.warning("rollback delete failed iid=%s", iid)
            raise
        # 全部创建成功 → 建状态并激活
        self.store.clear_run(keep_residents=False)
        self.store.kv_set("spec_text", _dump_yaml(spec))
        self.store.kv_set("run_id", run_id)
        world = state.world_from_spec(spec)
        world["lifecycle"] = "running"
        self._save_world(world)
        self.store.kv_set("clock", clock.new_clock(time.time()))
        self.store.kv_set("last_total", 0.0)
        self.store.kv_set("utt_seq", 0)
        rid_by_iid = {}
        for spec_res in spec.get("residents") or []:
            iid = created[len(rid_by_iid)]
            rid = spec_res["id"]
            rid_by_iid[iid] = rid
            self.store.put_resident(rid, iid, spec_res.get("name", ""), 
                                    state.resident_defaults(spec_res, iid))
            self.store.push_inbox(rid, self._opening_payload(spec))
        for iid in created:
            try:
                provision.activate(iid, True)
            except Exception as exc:
                raise TownError(f"激活居民失败：{exc}") from exc
        self.store.add_log({"at": time.time(), "what": f"世界初始化：{len(created)} 位居民就位"})
        return {"ok": True, "run_id": run_id,
                "residents": [{"rid": v, "iid": k} for k, v in rid_by_iid.items()]}

    def _opening_payload(self, spec: dict) -> dict:
        we = (spec.get("world_events") or {}).get("opening") or {}
        return events.payload("opening",
                              we.get("headline", "你在小镇醒来的第一天"),
                              we.get("body", ""))

    def _guard_no_running(self) -> None:
        stale = provision.town_owned_instances(self.store.kv_get("run_id"))
        if self.world().get("lifecycle") == "running" and stale:
            raise TownError("上一局还在运行——先 reset / restart / dissolve")

    def cleanup_stale(self) -> int:
        """清理上次中断留下的本镇半成品（边缘：初始化中途退出）。"""
        run_id = self.store.kv_get("run_id")
        n = 0
        for rec in provision.town_owned_instances():
            if run_id and rec["run"] == run_id:
                continue
            try:
                provision.delete_instance(rec["iid"])
                n += 1
            except Exception:  # noqa: BLE001 — 清理尽力而为
                pass
        return n

    # ── 时钟推进（由 ticker 每 5 秒调一次） ──

    def tick(self, now: float) -> None:
        world = self.world()
        clk = self.clock_state()
        if not world or not clk:
            return
        last_total = float(self.store.kv_get("last_total", 0.0))
        for day, phase in clock.phases_crossed(clk, now, last_total):
            if world.get("lifecycle") != "running":
                break
            world["day"], world["phase"] = day, phase
            world, self._advance_and_enqueue(world, now)
        self.store.kv_set("last_total", clock.total_game_seconds(clk, now))
        self._deliverer_pump(now)

    def _advance_and_enqueue(self, world: dict, now: float) -> dict:
        spec = self.spec() or {}
        residents = self.store.all_residents()
        new_world, new_residents, payloads = machine.advance(
            spec, world, residents, self._locations_or_raise())
        # 收件箱里的「听到的话/搭话/对抗/赠礼」并入本次醒来（FR-023 不即时唤醒）
        drained_ids: list[int] = []
        for rid in new_residents:
            for item_id, _item_rid, item in self.store.peek_inbox(rid):
                if item.get("kind") in ("heard", "approached", "combat", "gift"):
                    payloads.setdefault(rid, []).append(item)
                    drained_ids.append(item_id)
        for rid, res in new_residents.items():
            self.store.put_resident(rid, res.get("iid", ""), res.get("name", ""), res)
            merged = events.merge(payloads.get(rid) or [])
            self.store.push_inbox(rid, merged)
        for item_id in drained_ids:
            self.store.ack_inbox(item_id)   # 只清已并入的；开局事件/待投递保留
        self._save_world(new_world)
        self.store.add_log({"at": now, "what": f"时段推进：第{new_world['day']}天·{new_world['phase']}"})
        if new_world.get("lifecycle") == "ended":
            self.store.add_log({"at": now, "what": f"结局：{new_world.get('ending')}"})
        return new_world

    def _deliverer_pump(self, now: float) -> None:
        self._deliverer().pump(now)

    def _deliverer(self):
        from town.engine.gateway import Deliverer

        if getattr(self, "_deliverer_obj", None) is None:
            self._deliverer_obj = Deliverer(self.store)
        return self._deliverer_obj

    # ── 居民工具（caller=调用者实例 id，来自 X-DL-Instance，FR-046） ──

    def _resolve_caller(self, caller_iid: str) -> tuple[str, dict, dict]:
        rid = self.store.residents_by_iid().get(caller_iid or "")
        if not rid:
            raise TownError("你不是本镇居民（或世界未初始化）")
        res = self.store.get_resident(rid) or {}
        return rid, res, (self.spec() or {})

    def tool_look(self, caller_iid: str) -> str:
        rid, res, spec = self._resolve_caller(caller_iid)
        world = self.world()
        locs = self._locations_or_raise()
        loc = locs.get(res.get("loc"), {})
        here, nearby = [], []
        for other_rid, other in self.store.all_residents().items():
            if other_rid == rid:
                continue
            oloc = locs.get(other.get("loc"), {})
            other_name = f"{other.get('name')}（{other.get('doing') or '在做事'}）"
            if other.get("loc") == res.get("loc"):
                here.append(other_name)
            elif _dist(loc, oloc) <= 2.5:
                nearby.append(other_name)
        user = self.store.kv_get("user")
        if user and user.get("loc") == res.get("loc"):
            here.append(f"{user.get('name')}（{user.get('identity', '新人')}）")
        ambient = self._ambient_sounds(rid, res)
        phase_name = _phase_name(world.get("phase", ""))
        return (
            f"【所在】{loc.get('name', res.get('loc'))}（第{world.get('day')}天·{phase_name}）\n"
            f"【眼前】{'、'.join(here) if here else '这会儿没人'}"
            f"{'；不远处：' + '、'.join(nearby) if nearby else ''}\n"
            f"【你的身体】{needs.describe(res.get('drives') or {})}\n"
            f"【你的情绪】{_emotions_line(res)}\n"
            f"【四周】{ambient or '此刻没有话语声'}\n"
            "提示：听不清，走近才能听清（mcp_town_go）。"
        )

    def _ambient_sounds(self, rid: str, res: dict) -> str:
        """look 时的环境声：最近话语按距离降质后的现场版（只给自己听的那份）。"""
        locs = self._locations_or_raise()
        my_loc = locs.get(res.get("loc"), {})
        lines = []
        for utt in self.store.utterances_since(max(0, _utt_seq(self.store) - 12)):
            if utt["speaker_rid"] == rid:
                continue
            sp_loc = locs.get(utt["loc"], {})
            fake_listener = {rid: my_loc}
            routed = speech.route(dict(utt, speaker_rid=utt["speaker_rid"]), sp_loc, fake_listener)
            heard = routed.get(rid)
            if heard and heard["clarity"] in ("clear", "fuzzy"):
                lines.append(f"[{utt['speaker_name']}] {heard['text']}")
        return "\n".join(lines[:6])

    def tool_go(self, caller_iid: str, place: str = "", near: str = "") -> str:
        rid, res, spec = self._resolve_caller(caller_iid)
        locs = self._locations_or_raise()
        target = _resolve_place(locs, place)
        if near:
            for other_rid, other in self.store.all_residents().items():
                if other.get("name") == near or other_rid == near:
                    target = other.get("loc")
                    break
            user = self.store.kv_get("user")
            if user and (user.get("name") == near):
                target = user.get("loc")
        if not target:
            names = "、".join(v.get("name", k) for k, v in locs.items())
            raise TownError(f"没有叫「{place or near}」的地方（镇上有：{names}）")
        ok, note = rules.move_cost(res, locs, res.get("loc", ""), target)
        if not ok:
            raise TownError(note)
        res = dict(res)
        res["loc"] = target
        self.store.put_resident(rid, res["iid"], res["name"], res)
        dest = locs[target].get("name", target)
        return f"你走到了{dest}。{note}".strip()

    def tool_say(self, caller_iid: str, text: str, mode: str = "normal", to: str = "") -> str:
        rid, res, _spec = self._resolve_caller(caller_iid)
        return self._speak(rid, res, text, mode, to)

    def _speak(self, rid: str, res: dict, text: str, mode: str, to: str) -> str:
        if not text.strip():
            raise TownError("要说点什么")
        mode = mode if mode in (speech.VOICE_NORMAL, speech.VOICE_WHISPER, speech.VOICE_SHOUT) else speech.VOICE_NORMAL
        world = self.world()
        locs = self._locations_or_raise()
        seq = _next_seq(self.store)
        utt = {"seq": seq, "speaker_rid": rid, "speaker_name": res.get("name", ""),
               "loc": res.get("loc", ""), "mode": mode, "text": text.strip(),
               "day": world.get("day", 1), "phase": world.get("phase", "")}
        self.store.add_utterance(utt)
        listeners = {r: s for r, s in self.store.all_residents().items() if r != rid}
        user = self.store.kv_get("user")
        user_hears = None
        routed = speech.route(
            utt, locs.get(res.get("loc"), {}),
            {r: locs.get(s.get("loc"), {}) for r, s in listeners.items()},
            target_rid=_rid_by_name(listeners, to))
        for listener_rid, heard in routed.items():
            self.store.push_inbox(listener_rid, _heard_payload(utt, heard))
        if user:
            user_loc = locs.get(user.get("loc"), {})
            u_heard = speech.route(
                utt, locs.get(res.get("loc"), {}),
                {USER_RID: user_loc}, target_rid=_rid_by_name(listeners, to)).get(USER_RID)
            user_hears = u_heard
        self.store.add_log({"at": time.time(), "what": f"{res.get('name')} 在{locs.get(res.get('loc'), {}).get('name', '')}说：{text}"})
        reply = "你说了这句话。"
        if user_hears:
            reply += f"（{user.get('name', '新人')}{'听得清' if user_hears['clarity'] == 'clear' else '听到了模糊的版本'}）"
        return reply

    def tool_do(self, caller_iid: str, action_id: str, target: str = "") -> str:
        rid, res, spec = self._resolve_caller(caller_iid)
        world = self.world()
        spec_res = _spec_resident(spec, rid)
        if spec_res is None:
            raise TownError("规格里没有你的条目")
        seq = _next_seq(self.store)
        if action_id == "attack":
            return self._combat(caller_iid, rid, res, spec, target, seq)
        action = rules.find_action(spec_res, action_id)
        if action is None:
            raise TownError(f"你没有「{action_id}」这个专项（有的：{self._my_actions(spec_res)}）")
        ok, reason = rules.check_action(world, spec_res, res, action, self._locations_or_raise())
        if not ok:
            raise TownError(reason)
        success = rules.roll_success(world, res, action, seq)
        new_world, new_res = rules.apply_effects(world, res, action, success)
        new_res = dict(new_res)
        new_res["doing"] = action.get("name", action_id)
        self.store.put_resident(rid, new_res["iid"], new_res["name"], new_res)
        self._save_world(new_world)
        self.store.add_log({"at": time.time(), "what": f"{new_res['name']} {action.get('name')}（{'成' if success else '未成'}）"})
        if not success:
            return f"你试着{action.get('name')}，但没做成（饿或累都会让事情不顺利）。"
        return f"你{action.get('name')}完成。{_effects_note(action)}"

    def _combat(self, caller_iid: str, rid: str, res: dict, spec: dict, target_name: str, seq: int) -> str:
        world = self.world()
        residents = self.store.all_residents()
        defender_rid = _rid_by_name(residents, target_name)
        if not defender_rid:
            raise TownError(f"附近没有叫「{target_name}」的人（对抗要指名道姓）")
        defender = residents[defender_rid]
        if defender.get("loc") != res.get("loc"):
            raise TownError(f"{defender.get('name')} 不在这里，要对抗得先在同一地点")
        result = rules.attack(world, res, defender, seq)
        self.store.put_resident(rid, res["iid"], res["name"], result["attacker_state"])
        self.store.put_resident(defender_rid, defender["iid"], defender["name"], result["defender_state"])
        atk_emos = emotions_after(result["attacker_state"], result["won"])
        dfn_emos = emotions_after(result["defender_state"], not result["won"])
        self.store.put_resident(rid, res["iid"], res["name"],
                                dict(result["attacker_state"], emotions=atk_emos))
        self.store.put_resident(defender_rid, defender["iid"], defender["name"],
                                dict(result["defender_state"], emotions=dfn_emos))
        line = (f"对抗判定：你 {result['atk_power']}（攻{result['attacker_state']['stats'].get('atk', 0)}"
                f"+骰{result['atk_roll']}） 对 {result['defender']} {result['def_power']}"
                f"（防{result['defender_state']['stats'].get('def', 0)}+骰{result['def_roll']}）——"
                f"{'你赢了' if result['won'] else '你输了'}，伤害 {result['damage']}。")
        self.store.push_inbox(defender_rid, events.payload(
            "combat", f"{res.get('name')}向你发起攻击！",
            line + "（事情发生时你没能在场，醒来才知道）"))
        self.store.add_log({"at": time.time(), "what": f"对抗：{res.get('name')} vs {defender.get('name')} → 胜者={'攻方' if result['won'] else '守方'}"})
        return line

    def tool_give(self, caller_iid: str, thing: str, to: str, amount: int = 0) -> str:
        rid, res, _spec = self._resolve_caller(caller_iid)
        residents = self.store.all_residents()
        target_rid = _rid_by_name(residents, to)
        user = self.store.kv_get("user")
        if target_rid:
            target = residents[target_rid]
        elif user and user.get("name") == to:
            target = dict(user, rid=USER_RID)
        else:
            raise TownError(f"没有叫「{to}」的人")
        if target.get("loc") != res.get("loc"):
            raise TownError(f"{to} 不在这里，要给东西得当面")
        res, target = dict(res), dict(target)
        if amount:
            amount = max(0, int(amount))
            if res.get("coin", 0) < amount:
                raise TownError("你的钱不够")
            res["coin"] = res["coin"] - amount
            target["coin"] = target.get("coin", 0) + amount
            what = f"{amount} 枚金币"
        else:
            if thing not in (res.get("inventory") or {}):
                raise TownError(f"你没有「{thing}」")
            res["inventory"][thing] -= 1
            if res["inventory"][thing] <= 0:
                del res["inventory"][thing]
            target.setdefault("inventory", {})
            target["inventory"][thing] = target["inventory"].get(thing, 0) + 1
            what = thing
        _bump_emotion(target, "joy", 5)
        self.store.put_resident(rid, res["iid"], res["name"], res)
        if target_rid:
            self.store.put_resident(target_rid, target["iid"], target["name"], target)
            self.store.push_inbox(target_rid, events.payload(
                "gift", f"{res.get('name')}给了你{what}", "收下了。"))
        else:
            self.store.kv_set("user", target)
        self.store.add_log({"at": time.time(), "what": f"{res.get('name')} 给 {to} {what}"})
        return f"你把{what}交给了{to}。"

    # ── 用户角色（FR-041） ──

    def user_enter(self, name: str, identity: str) -> dict:
        spec = self.spec() or {}
        if self.world().get("lifecycle") != "running":
            raise TownError("世界还没开张——先 init")
        home = ((spec.get("residents") or [{}])[0].get("home")) if False else "inn"
        locs = self.locations()
        home = "inn" if "inn" in locs else next(iter(locs))
        user = state.user_defaults(name or "小白", identity or "刚到镇上的新人", home)
        user["loc"] = home
        self.store.kv_set("user", user)
        return {"ok": True, "user": _public_user(user, locs)}

    def user_move(self, place: str) -> dict:
        user = self.store.kv_get("user")
        if not user:
            raise TownError("先在页面里给自己起名字进入世界")
        locs = self._locations_or_raise()
        target = _resolve_place(locs, place)
        if not target:
            names = "、".join(v.get("name", k) for k, v in locs.items())
            raise TownError(f"没有叫「{place}」的地方（镇上有：{names}）")
        user = dict(user)
        ok, note = rules.move_cost(user, locs, user.get("loc", ""), target)
        if not ok:
            raise TownError(note)
        user["loc"] = target
        self.store.kv_set("user", user)
        return {"ok": True, "note": note}

    def user_say(self, text: str, mode: str = "normal", to: str = "") -> dict:
        """用户当面发言（FR-023：即时唤醒听得到的居民）。"""
        user = self.store.kv_get("user")
        if not user:
            raise TownError("先进入世界")
        world = self.world()
        locs = self._locations_or_raise()
        seq = _next_seq(self.store)
        utt = {"seq": seq, "speaker_rid": USER_RID, "speaker_name": user.get("name", "小白"),
               "loc": user.get("loc", ""), "mode": mode or speech.VOICE_NORMAL,
               "text": text.strip(), "day": world.get("day", 1), "phase": world.get("phase", "")}
        if not utt["text"]:
            raise TownError("要说点什么")
        self.store.add_utterance(utt)
        residents = self.store.all_residents()
        target_rid = _rid_by_name(residents, to) if to else ""
        routed = speech.route(
            utt, locs.get(user.get("loc"), {}),
            {r: locs.get(s.get("loc"), {}) for r, s in residents.items()},
            target_rid=target_rid)
        heard_by = []
        for listener_rid, heard in routed.items():
            if heard["clarity"] == "clear":
                # 当面听得清 → 即时投递（FR-023），收到即醒
                payload = events.payload(
                    "approached", f"{user.get('name')}当面对你说",
                    f"「{utt['text']}」\n（{user.get('identity', '新人')}，就在你面前，等你回应）")
                iid = self.store.resident_iid(listener_rid)
                ok, _err = gateway.send_now(iid, payload)
                if not ok:
                    self.store.push_inbox(listener_rid, payload)
            else:
                self.store.push_inbox(listener_rid, _heard_payload(utt, heard))
            heard_by.append(f"{residents[listener_rid].get('name')}（{_clarity_cn(heard['clarity'])}）")
        self.store.add_log({"at": time.time(), "what": f"{user.get('name')} 说：{utt['text']}"})
        if not heard_by:
            return {"ok": True, "heard_by": [], "note": "附近没有人听到——走近点再说话"}
        return {"ok": True, "heard_by": heard_by}

    # ── 控制（FR-009/010/011） ──

    def pause(self) -> dict:
        world, clk = self.world(), self.clock_state()
        if world.get("lifecycle") != "running":
            raise TownError("只有运行中的小镇能暂停")
        clock.pause(clk, time.time())
        world["lifecycle"] = "paused"
        self.store.kv_set("clock", clk)
        self._save_world(world)
        return {"ok": True}

    def resume(self) -> dict:
        world, clk = self.world(), self.clock_state()
        if world.get("lifecycle") != "paused":
            raise TownError("小镇不在暂停中")
        clock.resume(clk, time.time())
        world["lifecycle"] = "running"
        self.store.kv_set("clock", clk)
        self._save_world(world)
        return {"ok": True}

    def set_speed(self, speed: float) -> dict:
        clk = self.clock_state()
        if not clk:
            raise TownError("世界尚未初始化")
        clock.set_speed(clk, time.time(), float(speed))
        self.store.kv_set("clock", clk)
        return {"ok": True, "speed": clk.get("speed")}

    def reset(self) -> dict:
        """重置世界：世界值/事件回初始，居民实例与记忆保留（FR-009）。"""
        spec = self.spec()
        if spec is None:
            raise TownError("没有规格")
        run_id = self.store.kv_get("run_id") or uuid.uuid4().hex[:12]
        self.store.clear_run(keep_residents=True)   # 先清场，再铺新局
        world = state.world_from_spec(spec)
        world["lifecycle"] = "running"
        self.store.kv_set("world", world)
        self.store.kv_set("clock", clock.new_clock(time.time()))
        self.store.kv_set("last_total", 0.0)
        self.store.kv_set("utt_seq", 0)
        self.store.kv_set("spec_text", _dump_yaml(spec))
        self.store.kv_set("run_id", run_id)
        for spec_res in spec.get("residents") or []:
            fresh = state.resident_defaults(spec_res,
                                            self.store.resident_iid(spec_res["id"]))
            self.store.put_resident(spec_res["id"], fresh["iid"], fresh["name"], fresh)
            self.store.push_inbox(spec_res["id"], self._opening_payload(spec))
        return {"ok": True}

    def restart(self, builder_iid: str) -> dict:
        """重开一局：居民重建（记忆清零），世界值与事件回初始（FR-009）。"""
        spec = self.spec()
        if spec is None:
            raise TownError("没有规格")
        spec_text = _dump_yaml(spec)
        self._teardown_instances()               # 会清掉 spec_text——拆完重铺
        self.store.kv_set("spec_text", spec_text)
        return self.init_world(builder_iid, run_id=uuid.uuid4().hex[:12])

    def dissolve(self) -> dict:
        """解散：先存档全部居民，再批量停止并删除；存档失败中止（FR-010）。"""
        run_id = self.store.kv_get("run_id")
        targets = provision.town_owned_instances(run_id) if run_id else provision.town_owned_instances()
        if not targets:
            self.store.clear_run(keep_residents=False)
            return {"ok": True, "archived": 0, "removed": 0}
        archived: list[str] = []
        for rec in targets:
            try:
                path = provision.export_instance(rec["iid"], config.archives_dir())
                archived.append(str(path))
            except Exception as exc:  # noqa: BLE001 — 存档失败 → 中止删除（FR-010）
                raise TownError(f"存档失败，已中止删除（{rec['display_name']}）：{exc}") from exc
        removed = 0
        for rec in targets:
            try:
                provision.delete_instance(rec["iid"])
                removed += 1
            except Exception:  # noqa: BLE001
                logger.warning("dissolve delete failed iid=%s", rec["iid"])
        self.store.clear_run(keep_residents=False)
        self.store.kv_del("user")
        self.store.add_log({"at": time.time(), "what": f"小镇解散（存档 {len(archived)} 份，删除 {removed} 个实例）"})
        return {"ok": True, "archived": len(archived), "removed": removed, "archives": archived}

    def _teardown_instances(self) -> None:
        run_id = self.store.kv_get("run_id")
        for rec in provision.town_owned_instances(run_id) if run_id else []:
            try:
                provision.activate(rec["iid"], False)
            except Exception:  # noqa: BLE001
                pass
            try:
                provision.delete_instance(rec["iid"])
            except Exception:  # noqa: BLE001
                logger.warning("teardown delete failed iid=%s", rec["iid"])
        self.store.clear_run(keep_residents=False)

    # ── 页面状态（FR-042/043/044） ──

    def page_state(self, director: bool = False) -> dict:
        world = self.world()
        spec = self.spec() or {}
        locs = self.locations()
        clk = self.clock_state()
        now = time.time()
        day, phase = clock.game_day_phase(clk, now) if clk else (world.get("day", 1), world.get("phase", ""))
        residents = []
        for rid, res in self.store.all_residents().items():
            spec_res = _spec_resident(spec, rid) or {}
            item = {
                "rid": rid, "name": res.get("name"), "role": res.get("role"),
                "loc": res.get("loc"), "loc_name": locs.get(res.get("loc"), {}).get("name", ""),
                "doing": res.get("doing"),
                "drives": res.get("drives"), "emotions": res.get("emotions"),
                "story": spec_res.get("public_story", ""),
                "path_progress": int(res.get("path_idx", 0)),
                "path_total": len(spec_res.get("path") or []),
            }
            if director:
                item["secret"] = spec_res.get("secret_story", "")
                item["path"] = spec_res.get("path") or []
                item["path_step"] = (spec_res.get("path") or [{}])[min(res.get("path_idx", 0), max(0, len(spec_res.get("path") or [])) - 1) if spec_res.get("path") else 0]
            residents.append(item)
        ending = None
        if world.get("ending"):
            for e in spec.get("endings") or []:
                if e.get("id") == world.get("ending"):
                    ending = e.get("name")
        stage_name = ""
        for s in spec.get("stages") or []:
            if s.get("id") == world.get("stage"):
                stage_name = s.get("name", "")
        user = self.store.kv_get("user")
        return {
            "world": {"name": spec.get("name"), "logline": spec.get("logline"),
                      "stats": world.get("stats"), "stage": stage_name,
                      "day": day, "phase": _phase_name(phase),
                      "lifecycle": world.get("lifecycle"), "ending": ending},
            "locations": [{"id": k, "name": v.get("name"), "x": v.get("x"), "y": v.get("y")}
                          for k, v in locs.items()],
            "residents": residents,
            "user": _public_user(user, locs) if user else None,
            "rules": spec.get("rules") or [],
        }

    def feed(self, since_seq: int = 0) -> dict:
        """用户视角的时间线（FR-042：只呈现看得到听得到的）。"""
        user = self.store.kv_get("user")
        if not user:
            return {"items": []}
        locs = self.locations()
        my_loc = locs.get(user.get("loc"), {})
        items = []
        for utt in self.store.utterances_since(since_seq, 300):
            if utt["speaker_rid"] == USER_RID:
                items.append({"seq": utt["seq"], "who": "你", "text": utt["text"],
                              "day": utt["day"], "phase": _phase_name(utt["phase"])})
                continue
            sp = locs.get(utt["loc"], {})
            routed = speech.route(utt, sp, {USER_RID: my_loc})
            heard = routed.get(USER_RID)
            if heard:
                items.append({"seq": utt["seq"], "who": utt["speaker_name"],
                              "clarity": _clarity_cn(heard["clarity"]),
                              "text": heard["text"], "origin": heard["origin"],
                              "day": utt["day"], "phase": _phase_name(utt["phase"])})
        return {"items": items}


# ── 模块级小工具 ──


def _dump_yaml(spec: dict) -> str:
    import yaml

    return yaml.safe_dump(spec, allow_unicode=True, sort_keys=False)


def _dist(a: dict, b: dict) -> float:
    import math

    return math.hypot(float(a.get("x", 0)) - float(b.get("x", 0)),
                      float(a.get("y", 0)) - float(b.get("y", 0)))


def _phase_name(p: str) -> str:
    from town.spec.schema import PHASE_NAMES

    return PHASE_NAMES.get(p, p or "")


def _clarity_cn(c: str) -> str:
    return {"clear": "听得清", "fuzzy": "模糊", "sound": "只有声音", "notice": "察觉"}.get(c, c)


def _utt_seq(store) -> int:
    return int(store.kv_get("utt_seq", 0))


def _next_seq(store) -> int:
    seq = _utt_seq(store) + 1
    store.kv_set("utt_seq", seq)
    return seq


def _rid_by_name(residents: dict[str, dict], name: str) -> str:
    if not name:
        return ""
    for rid, res in residents.items():
        if res.get("name") == name or rid == name:
            return rid
    return ""


def _resolve_place(locs: dict[str, dict], name: str) -> str:
    """地点名 → 地点 id（id 直给也行，中文名/别称都认）。"""
    if not name:
        return ""
    if name in locs:
        return name
    for loc_id, loc in locs.items():
        if loc.get("name") == name:
            return loc_id
    return ""


def _spec_resident(spec: dict, rid: str) -> dict | None:
    for r in spec.get("residents") or []:
        if r.get("id") == rid:
            return r
    return None


def _heard_payload(utt: dict, heard: dict) -> dict:
    if heard["clarity"] == "clear":
        return events.payload("heard", f"{utt['speaker_name']}说",
                              f"「{heard['text']}」（在{heard.get('origin', '')}）")
    return events.payload("heard", f"{utt['speaker_name']}似乎说了什么", heard["text"])


def _effects_note(action: dict) -> str:
    notes = []
    for k, v in (action.get("effects") or {}).items():
        if isinstance(v, (int, float)):
            notes.append(f"{k}{'+' if v >= 0 else ''}{int(v)}")
    return f"（{'、'.join(notes)}）" if notes else ""


def _emotions_line(res: dict) -> str:
    import town.world.emotions as emotions

    return emotions.describe(res.get("emotions") or {})


def _bump_emotion(res: dict, key: str, delta: int) -> None:
    emos = res.setdefault("emotions", {})
    emos[key] = needs.clamp(emos.get(key, 0) + delta)


def emotions_after(res: dict, won: bool) -> dict:
    import town.world.emotions as emotions

    return emotions.on_combat_result(res.get("emotions") or {}, won)


def _public_user(user: dict, locs: dict) -> dict:
    return {"name": user.get("name"), "identity": user.get("identity"),
            "loc": user.get("loc"), "loc_name": locs.get(user.get("loc"), {}).get("name", ""),
            "drives": user.get("drives"), "coin": user.get("coin", 0)}
