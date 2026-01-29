from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from astrbot.api.message_components import At, Plain, Image, Record, Video, File
import asyncio
import random
import json
import os
import tempfile
from typing import Any
from astrbot.api import AstrBotConfig, logger

class StateStore:
    """内部存储类"""
    def __init__(self, file_path: str):
        self.file_path = file_path
        self._state: dict[str, Any] = {"taken": {}}
        self._lock = asyncio.Lock()
        os.makedirs(os.path.dirname(self.file_path), exist_ok=True)

    async def initialize(self) -> None:
        if not os.path.exists(self.file_path):
            await self._save()
            return
        try:
            data = await asyncio.to_thread(self._read_json_file)
            if isinstance(data, dict):
                async with self._lock:
                    taken = data.get("taken") or {}
                    self._state["taken"] = taken
        except Exception as e:
            logger.warning(f"copymessage: failed to load state file: {e}")

    def _read_json_file(self) -> dict:
        with open(self.file_path, encoding="utf-8") as f:
            return json.load(f)

    async def _save(self) -> None:
        async with self._lock:
            state = json.dumps(self._state, ensure_ascii=False, indent=2)
        try:
            await asyncio.to_thread(self._atomic_write, state)
        except Exception as e:
            logger.error(f"copymessage: failed to save state file: {e}")

    def _atomic_write(self, content: str) -> None:
        dir_name = os.path.dirname(self.file_path)
        base_name = os.path.basename(self.file_path)
        fd, tmp_path = tempfile.mkstemp(prefix=f".{base_name}.", dir=dir_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp:
                tmp.write(content)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, self.file_path)
        finally:
            if os.path.exists(tmp_path): os.remove(tmp_path)

    async def set_taken(self, self_id: str, group_id: str, user_id: int, name: str) -> None:
        async with self._lock:
            self._state.setdefault("taken", {})[group_id] = {"user_id": user_id, "name": name}
        await self._save()

    async def get_taken(self, self_id: str, group_id: str) -> dict | None:
        async with self._lock:
            return self._state.get("taken", {}).get(group_id)

    async def clear_taken(self, self_id: str, group_id: str) -> None:
        async with self._lock:
            self._state.get("taken", {}).pop(group_id, None)
        await self._save()

    async def get_any_taken(self) -> dict | None:
        """检查是否有任何群正在夺舍中"""
        async with self._lock:
            taken_dict = self._state.get("taken", {})
            if taken_dict:
                group_id = next(iter(taken_dict))
                data = taken_dict[group_id]
                return {"group_id": group_id, "user_id": data["user_id"], "name": data["name"]}
            return None

class CopyMessageService:
    """内部服务类"""
    async def set_group_card(self, client, group_id: int, user_id: int, card: str) -> bool:
        try:
            await client.api.call_action("set_group_card", group_id=group_id, user_id=user_id, card=card)
            return True
        except Exception as e:
            logger.error(f"set_group_card failed: {e}")
            return False

    async def set_nickname(self, client, nickname: str) -> bool:
        try:
            await client.api.call_action("set_qq_profile", nickname=nickname)
            return True
        except Exception as e:
            logger.error(f"set_qq_profile failed: {e}")
            return False

    async def set_avatar(self, client, avatar: str) -> bool:
        try:
            await client.api.call_action("set_qq_avatar", file=avatar)
            return True
        except Exception as e:
            logger.error(f"set_avatar failed: {e}")
            return False

    async def get_user_info(self, client, user_id: int) -> dict | None:
        try:
            return await client.api.call_action("get_stranger_info", user_id=user_id)
        except Exception as e:
            logger.error(f"get_user_info failed: {e}")
            return None

    async def get_group_member_info(self, client, group_id: int, user_id: int) -> dict | None:
        """获取用户在特定群的成员信息（包含群名片）"""
        try:
            return await client.api.call_action("get_group_member_info", group_id=group_id, user_id=user_id)
        except Exception as e:
            logger.error(f"get_group_member_info failed: {e}")
            return None

    async def get_group_info(self, client, group_id: int) -> dict | None:
        """获取群信息（用于显示群名称）"""
        try:
            return await client.api.call_action("get_group_info", group_id=group_id)
        except Exception as e:
            logger.error(f"get_group_info failed: {e}")
            return None

    def get_avatar_url(self, user_id: int) -> str:
        return f"https://q1.qlogo.cn/g?b=qq&nk={user_id}&s=640"

@register(
    "copymessage",
    "顾拾柒",
    "夺舍 QQ 群友：修改头像、昵称、群名片，并复读其消息。支持指定对象。",
    "1.5.0",
)
class CopyMessagePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        base_dir = os.path.dirname(__file__)
        self.store = StateStore(os.path.join(base_dir, "data", "state.json"))
        self.service = CopyMessageService()
        self.config = config

    async def initialize(self):
        await self.store.initialize()

    # ========== 消息监听 (高优先级，处理复读和自动回复) ==========
    
    @filter.event_message_type(filter.EventMessageType.ALL, priority=10)
    async def handle_message_logic(self, event: AstrMessageEvent):
        if not event.message_obj or not event.message_obj.group_id: return
        
        sender_id = str(event.message_obj.sender.user_id).strip()
        self_id = str(event.message_obj.self_id).strip()
        group_id = str(event.message_obj.group_id).strip()

        # 排除机器人自己
        if sender_id == self_id: return

        # 检查当前群是否有夺舍记录
        taken = await self.store.get_taken(self_id, group_id)
        if not taken: return

        target_id = str(taken.get("user_id", "")).strip()
        msg_str = event.message_str.strip()

        # 1. 执行复读 (如果是被夺舍的人发言)
        if target_id == sender_id:
            if msg_str.startswith("/"): return # 指令不复读
            
            # 构造新的消息链，过滤掉可能导致序列化失败的 Reply 等段
            new_chain = []
            for seg in event.message_obj.message:
                if isinstance(seg, Plain):
                    new_chain.append(Plain(seg.text))
                elif isinstance(seg, At):
                    new_chain.append(At(qq=seg.qq))
                elif isinstance(seg, Image):
                    new_chain.append(Image(file=seg.file, url=seg.url))
                elif isinstance(seg, (Record, Video, File)):
                    # 尽量保留多媒体段
                    new_chain.append(seg)
                # 显式跳过 Reply 等段，防止 JSON 序列化失败
            
            if not new_chain:
                return

            # 补全零宽字符防止被系统跳过
            if not any(isinstance(seg, Plain) for seg in new_chain):
                new_chain.append(Plain("\u200b"))
            
            # 如果配置了复读时 @ 目标
            if self.config.get("at_target_on_repeat", False):
                new_chain.append(At(qq=int(target_id)))
                
            yield event.chain_result(new_chain)
            return

        # 2. 执行被 @ 自动回复 (其他人发言)
        if self.config.get("auto_reply_enabled", True):
            # 检查消息段中是否包含 @ 机器人
            is_at_me = any(isinstance(seg, At) and str(seg.qq) == self_id for seg in event.message_obj.message)
            
            if is_at_me:
                # 如果是管理指令，则不触发“别吵”回复
                if msg_str.startswith("/"): return
                
                reply_list = self.config.get("auto_reply_text", ["此间的灵魂已被封印，莫要惊扰了这场禁忌的仪式。"])
                if not isinstance(reply_list, list):
                    reply_list = [str(reply_list)]
                
                reply_text = random.choice(reply_list)
                yield event.plain_result(reply_text)

    # ========== 标准指令 ==========

    @filter.command("夺舍")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def possess_now(self, event: AstrMessageEvent):
        if event.get_platform_name() != "aiocqhttp":
            yield event.plain_result("仅支持 QQ(Napcat/OneBot) 平台使用该功能。")
            return

        group_id = str(event.message_obj.group_id)
        any_taken = await self.store.get_any_taken()
        if any_taken and str(any_taken["group_id"]) != group_id:
            yield event.plain_result(f"夺舍失败：我正在群 {any_taken['group_id']} 中夺舍 {any_taken['name']}。请先解除该群的夺舍。")
            return

        target_id = next((str(seg.qq) for seg in event.message_obj.message if isinstance(seg, At)), None)
        if not target_id:
            yield event.plain_result("请 @ 一个你想夺舍的对象。")
            return

        client = event.bot
        self_id = str(event.message_obj.self_id)
        if target_id == self_id:
            yield event.plain_result("不能夺舍我自己。")
            return

        # 获取信息并修改形象
        user_info = await self.service.get_user_info(client, int(target_id))
        qq_nickname = user_info.get("nickname", str(target_id)) if user_info else str(target_id)
        member_info = await self.service.get_group_member_info(client, int(group_id), int(target_id))
        group_card = member_info.get("card") or qq_nickname if member_info else qq_nickname

        await self.service.set_group_card(client, int(group_id), int(self_id), group_card)
        await self.service.set_nickname(client, qq_nickname)
        await self.service.set_avatar(client, self.service.get_avatar_url(int(target_id)))

        await self.store.set_taken(self_id, group_id, target_id, qq_nickname)
        yield event.plain_result(
            f"🔮 禁忌的仪式已完成... \n"
            f"躯壳已易主，{qq_nickname}，你的意志将由我接管！\n"
            f"「灵魂共鸣度 100% —— 开启复读模式」"
        )

    @filter.command("解除夺舍")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def clear_possess(self, event: AstrMessageEvent):
        """解除夺舍，恢复默认形象。只能在夺舍发生的本群中执行。"""
        self_id, group_id = str(event.message_obj.self_id), str(event.message_obj.group_id)
        
        # 1. 检查当前群是否有夺舍记录
        taken = await self.store.get_taken(self_id, group_id)
        if not taken:
            # 2. 如果当前群没记录，检查全局是否有其他群正在夺舍
            any_taken = await self.store.get_any_taken()
            if any_taken:
                # 获取那个群的名称
                group_info = await self.service.get_group_info(event.bot, int(any_taken['group_id']))
                group_name = group_info.get("group_name", any_taken['group_id']) if group_info else any_taken['group_id']
                yield event.plain_result(f"解除失败：当前群没有夺舍。我正在群 {group_name}({any_taken['group_id']}) 中夺舍，请前往该群执行解除。")
            else:
                yield event.plain_result("目前全局暂无任何夺舍记录。")
            return

        # 3. 执行解除逻辑
        default_name = self.config.get("default_name", "2r.hk")
        default_avatar_qq = self.config.get("default_avatar_qq", 9892214)
        
        client = event.bot
        # 清空群名片 (恢复显示全局昵称)
        await self.service.set_group_card(client, int(group_id), int(self_id), "")
        # 恢复全局昵称
        await self.service.set_nickname(client, default_name)
        # 恢复头像
        await self.service.set_avatar(client, self.service.get_avatar_url(int(default_avatar_qq)))

        await self.store.clear_taken(self_id, group_id)
        yield event.plain_result(
            f"✨ 灵魂剥离程序启动... \n"
            f"宿命的枷锁已断开，这场虚伪的扮演到此为止。\n"
            f"幻象散去，真实的自我 —— {default_name}，再度降临！"
        )

    @filter.command("夺舍状态")
    async def possess_status(self, event: AstrMessageEvent):
        group_id, self_id = str(event.message_obj.group_id), str(event.message_obj.self_id)
        taken = await self.store.get_taken(self_id, group_id)
        if taken:
            yield event.plain_result(f"当前群正在夺舍：{taken['name']}（{taken['user_id']}）。")
            return
        any_taken = await self.store.get_any_taken()
        if any_taken:
            # 尝试获取群名称
            group_info = await self.service.get_group_info(event.bot, int(any_taken['group_id']))
            group_name = group_info.get("group_name", any_taken['group_id']) if group_info else any_taken['group_id']
            yield event.plain_result(f"当前群暂无夺舍，但我正在群 {group_name}({any_taken['group_id']}) 中夺舍 {any_taken['name']}。")
            return
        yield event.plain_result("目前全局暂无任何夺舍记录。")
