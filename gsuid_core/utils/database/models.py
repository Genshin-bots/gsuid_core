import asyncio
from typing import Dict, List, Type, Union, Optional, Sequence

from sqlmodel import Field, Index, col, select, update
from sqlalchemy import Row, UniqueConstraint, or_, func, delete, distinct
from sqlalchemy.ext.asyncio import AsyncSession

from gsuid_core.bot import Bot
from gsuid_core.gss import gss
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event, Message
from gsuid_core.message_models import ButtonType

from .base_models import (
    Bind,
    Push,
    User,
    Cache,
    BaseModel,
    BaseIDModel,
    BaseBotIDModel,
    with_session,
    with_read_session,
)

# 订阅表没有唯一约束。锁要包住提交，第二条才能看见第一条。
_OWNER_SUBSCRIBE_LOCK: asyncio.Lock | None = None
_OWNER_SUBSCRIBE_LOOP: asyncio.AbstractEventLoop | None = None


def _owner_subscribe_lock() -> asyncio.Lock:
    """锁绑在当前事件循环上。测试里多次 asyncio.run 不能复用上一轮的锁。"""
    global _OWNER_SUBSCRIBE_LOCK, _OWNER_SUBSCRIBE_LOOP
    loop = asyncio.get_running_loop()
    lock = _OWNER_SUBSCRIBE_LOCK
    if lock is None or _OWNER_SUBSCRIBE_LOOP is not loop:
        lock = asyncio.Lock()
        _OWNER_SUBSCRIBE_LOCK = lock
        _OWNER_SUBSCRIBE_LOOP = loop
    return lock


class Subscribe(BaseModel, table=True):
    __table_args__ = (
        Index(
            "ix_subscribe_task_name_uid",
            "task_name",
            "uid",
        ),
        {"extend_existing": True},
    )

    WS_BOT_ID: Optional[str] = Field(title="WS机器人ID", default=None)
    group_id: Optional[str] = Field(title="群ID", default=None, index=True)
    task_name: str = Field(title="任务名称", default=None, index=True)
    bot_self_id: str = Field(title="机器人自身ID", default=None)
    user_type: str = Field(title="发送类型", default=None)
    extra_message: Optional[str] = Field(title="额外消息", default=None)
    uid: Optional[str] = Field(title="账户ID", default=None, index=True)
    extra_data: Optional[str] = Field(title="额外消息2", default=None)
    msg_id: Optional[str] = Field(title="消息ID", default=None)

    @classmethod
    async def ensure_owner(cls, event: Event) -> None:
        """确认主人订阅。锁包住提交，并发调用只会留下一行。"""
        async with _owner_subscribe_lock():
            await cls._ensure_owner_row(event)

    @classmethod
    @with_session
    async def _ensure_owner_row(cls, session: AsyncSession, event: Event) -> None:
        stmt = select(cls).where(
            col(cls.user_id) == event.user_id,
            col(cls.task_name) == "主人用户",
            col(cls.bot_id) == event.bot_id,
        )
        result = await session.execute(stmt)
        blank: Optional["Subscribe"] = None
        for row in result.scalars().all():
            if not isinstance(row, cls):
                continue
            if row.WS_BOT_ID == event.WS_BOT_ID:
                return
            if not row.WS_BOT_ID and blank is None:
                blank = row
        if blank is not None:
            blank.WS_BOT_ID = event.WS_BOT_ID
            return
        session.add(
            cls(
                user_id=event.user_id,
                bot_id=event.bot_id,
                group_id=event.group_id,
                task_name="主人用户",
                bot_self_id=event.bot_self_id,
                user_type=event.user_type,
                WS_BOT_ID=event.WS_BOT_ID,
                msg_id=event.msg_id,
            )
        )

    async def send(
        self,
        reply: Optional[
            Union[
                Message,
                List[Message],
                List[str],
                str,
                bytes,
            ]
        ] = None,
        option_list: Optional[ButtonType] = None,
        unsuported_platform: bool = False,
        sep: str = "\n",
        command_tips: str = "请输入以下命令之一:",
        command_start_text: str = "",
        force_direct: bool = False,
        extra_metadata: Optional[Dict[str, object]] = None,
    ) -> int:
        if force_direct or self.user_type == "direct":
            user_type = "direct"
            group_id = None
        elif self.user_type == "channel":
            user_type = "channel"
            group_id = self.group_id
        elif self.user_type == "sub_channel":
            user_type = "sub_channel"
            group_id = self.group_id
        else:
            user_type = "group"
            group_id = self.group_id

        from gsuid_core.message_history import get_history_manager

        hm = get_history_manager()
        target_id = group_id if user_type != "direct" else self.user_id
        resolved_ws, matched_ws = hm.pick_active_ws_bot_id(
            ws_bot_id=self.WS_BOT_ID,
            bot_id=self.bot_id,
            bot_self_id=self.bot_self_id,
            target_type=user_type,
            target_id=target_id,
            active_bots=gss.active_bot,
        )
        if not resolved_ws:
            if self.WS_BOT_ID:
                logger.error(t("log.database.subscription_bot_exist_cannot_send", p0=self.WS_BOT_ID))
            return -1
        if self.WS_BOT_ID and not matched_ws:
            logger.error(t("log.database.subscription_bot_exist_cannot_send", p0=self.WS_BOT_ID))
            return -1
        if self.WS_BOT_ID and self.WS_BOT_ID != resolved_ws:
            logger.info(t("log.database.subscription_ws_bot_id_invalid", p0=self.WS_BOT_ID, ws_bot_id=resolved_ws))
        if self.WS_BOT_ID != resolved_ws and matched_ws:
            self.WS_BOT_ID = resolved_ws
            await self.update_data(user_id=self.user_id, bot_id=self.bot_id, WS_BOT_ID=resolved_ws)

        res_bid, res_self = hm.resolve_session_identity(
            ws_bot_id=resolved_ws, bot_id=self.bot_id, target_type=user_type, target_id=target_id
        )
        eff_self_id = self.bot_self_id if (self.bot_self_id and self.bot_self_id != "0") else res_self
        eff_bot_id = res_bid if (not self.bot_id or self.bot_id == resolved_ws) and res_bid else self.bot_id
        BOT = gss.active_bot[resolved_ws]
        ev = Event(
            bot_id=eff_bot_id,
            user_id=self.user_id,
            bot_self_id=eff_self_id,
            user_type=user_type,
            group_id=group_id,
            real_bot_id=eff_bot_id,
            msg_id=self.msg_id or "",
            WS_BOT_ID=BOT.bot_id,
        )
        eff_meta: Optional[Dict[str, object]] = extra_metadata
        if eff_meta is None and reply is not None and not option_list and user_type != "direct":
            eff_meta = {"speech_channel": "plugin_broadcast", "source_label": self.task_name or "订阅推送"}
        bot = Bot(BOT, ev)
        if eff_meta is not None and not option_list and reply is not None:
            await bot.send(reply, extra_metadata=eff_meta)
            return 0
        await bot.send_option(
            reply=reply,
            option_list=option_list,
            unsuported_platform=unsuported_platform,
            sep=sep,
            command_tips=command_tips,
            command_start_text=command_start_text,
        )
        return 0


class CoreTag(BaseIDModel, table=True):
    tag_type: str = Field(default="DIRECT", title="类型")  # GROUP
    tag_id: str = Field(default="1", title="群或用户ID")
    tag_name: str = Field(default="默认用户", title="标记名称")

    @classmethod
    @with_session
    async def insert_tag(
        cls,
        session: AsyncSession,
        tag_type: str,
        uid: str,
        tag_name: Optional[str] = None,
    ) -> int:
        if not tag_name:
            tag_name = "默认用户"
        await cls.full_insert_data(
            tag_type=tag_type,
            tag_id=uid,
            tag_name=tag_name,
        )
        return 1

    @classmethod
    @with_session
    async def delete_tag(
        cls,
        session: AsyncSession,
        tag_type: str,
        uid: str,
        tag_name: Optional[str],
    ) -> int:
        await cls.delete_row(tag_type=tag_type, uid=uid, tag_name=tag_name)
        return 1


class CoreUser(BaseBotIDModel, table=True):
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "group_id",
            "user_name",
            name="record_coreuser",
        ),
        Index("idx_user_id", "user_id"),
        Index("idx_coreuser_group_id", "group_id"),
        {"extend_existing": True},
    )

    user_id: str = Field(default=None, title="账号")
    group_id: Optional[str] = Field(default=None, title="群号")
    user_name: Optional[str] = Field(default="1", title="用户名")
    user_icon: Optional[str] = Field(default="1", title="用户头像")
    # i18n 用户语言偏好（Lang 枚举值, 如 zh-cn / en）；None 表示跟随全局 LANGUAGE
    language: Optional[str] = Field(default=None, title="用户语言")

    @classmethod
    async def get_user_lang(
        cls,
        user_id: str,
        bot_id: Optional[str] = None,
    ) -> str:
        """获取某用户的语言偏好（i18n 快捷方法）。

        用户表 language 有效则用之，否则回落部署者侧全局 LANGUAGE。
        """
        from gsuid_core.i18n import get_lang, is_supported

        if bot_id is None:
            data = await cls.base_select_data(user_id=user_id)
        else:
            data = await cls.base_select_data(user_id=user_id, bot_id=bot_id)
        lang = data.language if data is not None else None
        if lang is not None and is_supported(lang):
            return lang
        return get_lang()

    @classmethod
    async def set_user_lang(
        cls,
        user_id: str,
        bot_id: str,
        language: Optional[str],
    ) -> int:
        """设置某用户的语言偏好；language 为 None 表示清除、跟随全局。"""
        return await cls.update_data_by_xx(
            {"user_id": user_id, "bot_id": bot_id},
            language=language,
        )

    @classmethod
    @with_read_session
    async def get_group_ids_for_user(
        cls,
        session: AsyncSession,
        user_id: str,
        bot_id: str = "",
        cap: int = 50,
    ) -> list[str]:
        if not user_id or cap <= 0:
            return []
        stmt = select(col(cls.group_id)).where(col(cls.user_id) == user_id)
        if bot_id:
            stmt = stmt.where(col(cls.bot_id) == bot_id)
        rows = (await session.execute(stmt.distinct().limit(cap))).all()
        return [gid.strip() for (gid,) in rows if isinstance(gid, str) and gid.strip()]

    @classmethod
    @with_session
    async def clean_repeat_user(cls, session: AsyncSession):
        # 1. 仅查询去重所需的必要字段，避免全量加载
        statement = select(cls.bot_id, cls.user_id, cls.group_id, cls.user_name)
        results = await session.execute(statement)
        all_rows: Sequence[Row] = results.all()

        logger.info(t("log.database.clean_repeat_user_found_records_total_cleanup", p0=len(all_rows)))

        seen = set()
        to_delete_ids = []

        # 2. 在 Python 内存中高效筛选重复 ID
        for row in all_rows:
            # 逻辑：group_id 为 "1" 或者 组合键已存在
            identifier = (row.bot_id, row.user_id, row.group_id)

            if row.group_id == "1" or identifier in seen:
                to_delete_ids.append(row.id)
            else:
                seen.add(identifier)

        # 3. 分批删除（每批 2000 条），防止 SQL 语句过长或锁表时间过久
        if to_delete_ids:
            batch_size = 2000
            for i in range(0, len(to_delete_ids), batch_size):
                batch = to_delete_ids[i : i + batch_size]
                await session.execute(delete(cls).where(col(cls.id).in_(batch)))
                logger.info(t("log.database.clean_repeat_user_deleted_duplicate", p0=len(batch)))

            await session.commit()

        return len(to_delete_ids)

    @classmethod
    @with_read_session
    async def get_names_by_ids(
        cls,
        session: AsyncSession,
        user_ids: List[str],
        bot_id: Optional[str] = None,
    ) -> Dict[str, str]:
        """一批 user_id → 昵称。"""
        if not user_ids:
            return {}

        statement = select(cls.user_id, cls.user_name).where(col(cls.user_id).in_(user_ids))
        if bot_id:
            statement = statement.where(col(cls.bot_id) == bot_id)

        names: Dict[str, str] = {}
        for user_id, user_name in (await session.execute(statement)).all():
            text = str(user_name or "").strip()
            if text and text != "1":
                names.setdefault(str(user_id), text)
        return names

    @classmethod
    @with_read_session
    async def get_all_user(
        cls,
        session: AsyncSession,
    ):
        result: Optional[Sequence[Type["CoreUser"]]] = await cls.select_rows(True)
        return result

    @classmethod
    @with_read_session
    async def get_all_user_list(
        cls,
        session: AsyncSession,
    ):
        data: List[str] = []
        result = await cls.get_all_user()
        if result:
            data = [i.user_id for i in result]
            data = list(set(data))
        return data

    @classmethod
    @with_read_session
    async def get_distinct_user_count(
        cls,
        session: AsyncSession,
    ) -> int:
        """获取 distinct user_id 数量，避免把全表加载到内存再 len()。"""
        result = await session.execute(select(func.count(distinct(col(cls.user_id)))))
        return int(result.scalar_one() or 0)

    @classmethod
    @with_read_session
    async def get_group_all_user(
        cls,
        session: AsyncSession,
        group_id: str,
    ):
        result: Optional[Sequence[Type["CoreUser"]]] = await cls.select_rows(group_id=group_id)
        return result

    @classmethod
    @with_read_session
    async def get_group_all_user_count(
        cls,
        session: AsyncSession,
        group_id: str,
    ):
        result = await cls.get_group_all_user(group_id)
        return len(result) if result else 0

    @classmethod
    async def insert_user(
        cls,
        bot_id: str,
        user_id: str,
        group_id: Optional[str],
        user_name: Optional[str],
        user_icon: Optional[str],
    ) -> int:
        # 每条消息都会进来。画像没变时只读，不占写闸门。
        matched = await cls.base_select_data(
            bot_id=bot_id,
            user_id=user_id,
            group_id=group_id,
            user_name=user_name,
            user_icon=user_icon,
        )
        if matched is not None:
            return 1
        return await cls._insert_user_if_changed(
            bot_id,
            user_id,
            group_id,
            user_name,
            user_icon,
        )

    @classmethod
    @with_session
    async def _insert_user_if_changed(
        cls,
        session: AsyncSession,
        bot_id: str,
        user_id: str,
        group_id: Optional[str],
        user_name: Optional[str],
        user_icon: Optional[str],
    ) -> int:
        data_full: Optional["CoreUser"] = await cls.base_select_data(
            bot_id=bot_id,
            user_id=user_id,
            group_id=group_id,
            user_name=user_name,
            user_icon=user_icon,
        )

        if data_full:
            return 1

        data: Optional["CoreUser"] = await cls.base_select_data(
            bot_id=bot_id,
            user_id=user_id,
            group_id=group_id,
        )

        opt = {}
        if user_name is not None:
            opt["user_name"] = user_name
        else:
            opt["user_name"] = "1"

        if user_icon is not None:
            opt["user_icon"] = user_icon
        else:
            opt["user_icon"] = "1"

        if not data:
            await cls.full_insert_data(
                bot_id=bot_id,
                user_id=user_id,
                group_id=group_id,
                **opt,
            )
        else:
            await cls.update_data_by_xx(
                {
                    "bot_id": bot_id,
                    "user_id": user_id,
                    "group_id": group_id,
                },
                **opt,
            )

        """
        if not await CoreTag.data_exist(
            tag_type='DIRECT', tag_id=user_id, tag_name='默认用户'
        ):
            await CoreTag.insert_tag(tag_type='DIRECT', uid=user_id)
        """

        return 1


class CoreGroup(BaseBotIDModel, table=True):
    __table_args__ = (
        UniqueConstraint(
            "group_id",
            "group_name",
            name="record_coregroup",
        ),
        Index("idx_coregroup_group_id", "group_id"),
        {"extend_existing": True},
    )

    group_id: str = Field(default="1", title="群号")
    group_count: int = Field(default=0, title="群活跃人数(每天更新)")
    group_name: str = Field(default="1", title="群名")
    group_icon: str = Field(default="1", title="群头像")

    @classmethod
    @with_session
    async def clean_repeat_group(cls, session: AsyncSession):
        statement = select(cls.id, cls.bot_id, cls.group_id)
        results = await session.execute(statement)
        all_rows = results.all()

        logger.info(t("log.database.clean_repeat_group_found_records_total_cleanup", p0=len(all_rows)))

        seen = set()
        to_delete_ids = []

        # 2. 线性扫描去重
        for row in all_rows:
            identifier = (row.bot_id, row.group_id)

            if row.group_id == "1" or identifier in seen:
                to_delete_ids.append(row.id)
            else:
                seen.add(identifier)

        # 3. 执行批量删除
        if to_delete_ids:
            batch_size = 2000
            for i in range(0, len(to_delete_ids), batch_size):
                batch = to_delete_ids[i : i + batch_size]
                await session.execute(delete(cls).where(col(cls.id).in_(batch)))
                logger.info(t("log.database.clean_repeat_group_deleted_duplicate", p0=len(batch)))

            await session.commit()

        return len(to_delete_ids)

    @classmethod
    @with_read_session
    async def get_all_group(
        cls,
        session: AsyncSession,
    ) -> Sequence[Type["CoreGroup"]]:
        result: Optional[Sequence[Type["CoreGroup"]]] = await cls.select_rows(True)
        return result

    @classmethod
    @with_read_session
    async def get_all_group_list(
        cls,
        session: AsyncSession,
    ):
        data: List[str] = []
        result = await cls.get_all_group()
        if result:
            data = [i.group_id for i in result]
            data = list(set(data))
        return data

    @classmethod
    @with_read_session
    async def get_distinct_group_count(
        cls,
        session: AsyncSession,
    ) -> int:
        """获取 distinct group_id 数量，避免把全表加载到内存再 len()。"""
        result = await session.execute(select(func.count(distinct(col(cls.group_id)))))
        return int(result.scalar_one() or 0)

    @classmethod
    @with_session
    async def insert_group(
        cls,
        session: AsyncSession,
        bot_id: str,
        group_id: str,
    ) -> int:
        data: Optional["CoreGroup"] = await cls.base_select_data(bot_id=bot_id, group_id=group_id)
        if not data:
            await cls.full_insert_data(
                bot_id=bot_id,
                group_id=group_id,
            )
        return 1


class GsBind(Bind, table=True):
    __table_args__ = {"extend_existing": True}

    uid: Optional[str] = Field(default=None, title="原神UID")
    sr_uid: Optional[str] = Field(default=None, title="星铁UID")
    bb_uid: Optional[str] = Field(default=None, title="崩坏二UID")
    bbb_uid: Optional[str] = Field(default=None, title="崩坏三UID")
    zzz_uid: Optional[str] = Field(default=None, title="绝区零UID")
    wd_uid: Optional[str] = Field(default=None, title="未定UID")
    pp_uid: Optional[str] = Field(default=None, title="星布谷地UID")
    mys_id: Optional[str] = Field(default=None, title="米游社通行证")


class GsUser(User, table=True):
    __table_args__ = {"extend_existing": True}
    cookie: str = Field(
        default=None,
        title="Cookie",
        schema_extra={"json_schema_extra": {"hint": "发送扫码登陆"}},
    )
    stoken: Optional[str] = Field(
        default=None,
        title="Stoken",
        schema_extra={"json_schema_extra": {"hint": "发送扫码登陆"}},
    )
    push_switch: str = Field(
        default="off",
        title="全局推送开关",
        schema_extra={"json_schema_extra": {"hint": "gs开启推送"}},
    )
    sign_switch: str = Field(
        default="off",
        title="自动签到",
        schema_extra={"json_schema_extra": {"hint": "gs开启自动签到"}},
    )
    sr_sign_switch: str = Field(
        default="off",
        title="崩铁自动签到",
        schema_extra={"json_schema_extra": {"hint": "sr开启自动签到"}},
    )
    zzz_sign_switch: str = Field(
        default="off",
        title="绝区零自动签到",
        schema_extra={"json_schema_extra": {"hint": "zzz开启自动签到"}},
    )
    uid: Optional[str] = Field(default=None, title="原神UID")
    sr_uid: Optional[str] = Field(default=None, title="星铁UID")
    bb_uid: Optional[str] = Field(default=None, title="崩坏二UID")
    bbb_uid: Optional[str] = Field(default=None, title="崩坏三UID")
    zzz_uid: Optional[str] = Field(default=None, title="绝区零UID")
    wd_uid: Optional[str] = Field(default=None, title="未定UID")
    pp_uid: Optional[str] = Field(default=None, title="星布谷地UID")
    mys_id: Optional[str] = Field(default=None, title="米游社通行证")
    region: Optional[str] = Field(default=None, title="原神地区")
    sr_region: Optional[str] = Field(default=None, title="星铁地区")
    zzz_region: Optional[str] = Field(default=None, title="绝区零地区")
    bb_region: Optional[str] = Field(default=None, title="崩坏二地区")
    bbb_region: Optional[str] = Field(default=None, title="崩坏三地区")
    wd_region: Optional[str] = Field(default=None, title="未定地区")
    bbs_switch: str = Field(
        default="off",
        title="自动米游币",
        schema_extra={"json_schema_extra": {"hint": "gs开启自动米游币"}},
    )
    draw_switch: str = Field(
        default="off",
        title="自动留影叙佳期",
        schema_extra={"json_schema_extra": {"hint": "gs开启自动留影叙佳期"}},
    )
    sr_push_switch: str = Field(default="off", title="星铁全局推送开关")
    zzz_push_switch: str = Field(default="off", title="星铁全局推送开关")
    fp: Optional[str] = Field(default=None, title="Fingerprint")
    device_id: Optional[str] = Field(default=None, title="设备ID")
    device_info: Optional[str] = Field(
        default=None,
        title="设备fp",
        schema_extra={"json_schema_extra": {"hint": "mys设备登陆"}},
    )


class GsCache(Cache, table=True):
    __table_args__ = {"extend_existing": True}
    cookie: str = Field(default=None, title="Cookie")
    uid: Optional[str] = Field(default=None, title="原神UID")
    sr_uid: Optional[str] = Field(default=None, title="星铁UID")
    mys_id: Optional[str] = Field(default=None, title="米游社通行证")


class GsPush(Push, table=True):
    __table_args__ = {"extend_existing": True}
    bot_id: str = Field(title="平台")
    uid: str = Field(default=None, title="原神UID")
    coin_push: Optional[str] = Field(
        title="洞天宝钱推送",
        default="off",
        schema_extra={"json_schema_extra": {"hint": "gs开启宝钱"}},
    )
    coin_value: Optional[int] = Field(title="洞天宝钱阈值", default=2100)
    coin_is_push: Optional[str] = Field(title="洞天宝钱是否已推送", default="off")
    resin_push: Optional[str] = Field(
        title="体力推送",
        default="off",
        schema_extra={"json_schema_extra": {"hint": "gs开启体力"}},
    )
    resin_value: Optional[int] = Field(title="体力阈值", default=140)
    resin_is_push: Optional[str] = Field(title="体力是否已推送", default="off")
    go_push: Optional[str] = Field(
        title="派遣推送",
        default="off",
        schema_extra={"json_schema_extra": {"hint": "gs开启派遣"}},
    )
    go_value: Optional[int] = Field(title="派遣阈值", default=300)
    go_is_push: Optional[str] = Field(title="派遣是否已推送", default="off")
    transform_push: Optional[str] = Field(
        title="质变仪推送",
        default="off",
        schema_extra={"json_schema_extra": {"hint": "gs开启质变仪"}},
    )
    transform_value: Optional[int] = Field(title="质变仪阈值", default=1000)
    transform_is_push: Optional[str] = Field(title="质变仪是否已推送", default="off")


class GsUID(BaseIDModel, table=True):
    main_uid: str = Field(title="主UID")
    game_name: Optional[str] = Field(title="游戏名称", default=None)
    uid_1: Optional[str] = Field(title="UID1", default=None)
    uid_2: Optional[str] = Field(title="UID2", default=None)
    uid_3: Optional[str] = Field(title="UID3", default=None)
    uid_4: Optional[str] = Field(title="UID4", default=None)

    @classmethod
    @with_session
    async def _get_main_uid(
        cls,
        session: AsyncSession,
        uid: str,
        game_name: Optional[str] = None,
    ) -> Optional["GsUID"]:
        stmt = (
            select(cls)
            .where(
                or_(
                    cls.main_uid == uid,  # type: ignore
                    cls.uid_1 == uid,  # type: ignore
                    cls.uid_2 == uid,  # type: ignore
                    cls.uid_3 == uid,  # type: ignore
                    cls.uid_4 == uid,  # type: ignore
                )
            )
            .where(cls.game_name == game_name)
        )
        results = await session.execute(stmt)
        data = results.scalars().all()
        if data:
            return data[0]
        else:
            return None

    @classmethod
    @with_session
    async def get_main_uid(
        cls,
        session: AsyncSession,
        uid: str,
        game_name: Optional[str] = None,
    ) -> str:
        data = await cls._get_main_uid(uid, game_name)
        if data:
            return data.main_uid
        else:
            return uid

    @classmethod
    @with_session
    async def uid_exist(
        cls,
        session: AsyncSession,
        uid: str,
        game_name: Optional[str] = None,
    ) -> Optional[str]:
        data = await cls._get_main_uid(uid, game_name)
        if data:
            return data.main_uid
        else:
            return None

    @classmethod
    @with_session
    async def update_data(
        cls,
        session: AsyncSession,
        uid: str,
        game_name: Optional[str] = None,
        **data,
    ):
        sql = update(cls).where(cls.main_uid == uid)  # type: ignore
        sql = sql.where(cls.game_name == game_name)  # type: ignore
        if data is not None:
            query = sql.values(**data)
            query.execution_options(synchronize_session="fetch")
            await session.execute(query)
            return 0
        return -1
        return -1
