"""米哈游 5 张核心 SQLModel 表的 30 天惰性兜底定义（仅在未装 core_mihoyo 时按需导入）。"""

from __future__ import annotations

from typing import Optional

from sqlmodel import Field, col, or_, select
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from .base_models import (
    Bind,
    Push,
    User,
    Cache,
    BaseIDModel,
    with_session,
)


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
    __table_args__ = {"extend_existing": True}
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
                    col(cls.main_uid) == uid,
                    col(cls.uid_1) == uid,
                    col(cls.uid_2) == uid,
                    col(cls.uid_3) == uid,
                    col(cls.uid_4) == uid,
                )
            )
            .where(col(cls.game_name) == game_name)
        )
        results = await session.execute(stmt)
        data = results.scalars().all()
        return data[0] if data else None

    @classmethod
    @with_session
    async def get_main_uid(
        cls,
        session: AsyncSession,
        uid: str,
        game_name: Optional[str] = None,
    ) -> str:
        data = await cls._get_main_uid(uid, game_name)
        return data.main_uid if data else uid

    @classmethod
    @with_session
    async def uid_exist(
        cls,
        session: AsyncSession,
        uid: str,
        game_name: Optional[str] = None,
    ) -> Optional[str]:
        data = await cls._get_main_uid(uid, game_name)
        return data.main_uid if data else None

    @classmethod
    @with_session
    async def update_data(
        cls,
        session: AsyncSession,
        uid: str,
        game_name: Optional[str] = None,
        **data: str | None,
    ) -> int:
        sql = update(cls).where(col(cls.main_uid) == uid).where(col(cls.game_name) == game_name)
        if data:
            query = sql.values(**data)
            query.execution_options(synchronize_session="fetch")
            await session.execute(query)
            return 0
        return -1


__all__ = ["GsBind", "GsCache", "GsPush", "GsUID", "GsUser"]
