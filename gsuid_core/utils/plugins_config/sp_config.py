from typing import Dict

from .models import GSC, GsIntConfig, GsStrConfig, GsBoolConfig, GsListStrConfig

SP_CONIFG: Dict[str, GSC] = {
    "HelpMode": GsStrConfig(
        "帮助模式",
        "帮助模式",
        "dark",
        ["light", "dark"],
    ),
    "AtSenderPos": GsStrConfig(
        "@发送者位置",
        "消息@发送者的位置",
        "消息最前",
        ["消息最前", "消息最后"],
    ),
    "ReplyWithMention": GsBoolConfig(
        "命令回复时@发送人",
        "仅在群聊命令回复中生效，自动@命令触发者",
        False,
    ),
    "ReplyWithQuote": GsBoolConfig(
        "命令回复时引用原消息",
        "仅在群聊命令回复中生效，自动引用触发命令的消息",
        False,
    ),
    "SameUserEventCD": GsIntConfig(
        "启用同个人触发命令CD(0为不启用)",
        "启用同个人触发命令CD(0为不启用)",
        0,
        3600,
        [0, 1, 2, 3, 5, 10, 15, 30],
    ),
    "FilterBotMessage": GsBoolConfig(
        "过滤机器人消息",
        "开启后发送者是机器人的消息只写入会话管理历史，不触发插件与AI",
        False,
    ),
    "FilterOnlyAtOtherBot": GsBoolConfig(
        "过滤纯艾特其他机器人",
        "开启后整条消息只艾特了其他机器人（没艾特本机、也没艾特到真人）时只写入会话管理历史，不触发插件与AI",
        False,
    ),
    "BlackList": GsListStrConfig(
        "黑名单",
        "黑名单用户/群, 不会触发任何命令",
        [],
    ),
    "ShieldQQBot": GsListStrConfig(
        "含@该ID时消息禁止响应",
        "当消息中包含@QQ机器人时禁止Core响应其他平台",
        ["38890", "28541", "28542"],
        ["38890", "28541", "28542"],
    ),
    "EnableForwardMessage": GsStrConfig(
        "是否允许发送合并转发",
        "可选循环发送、合并消息、合并转发、禁止",
        "允许",
        [
            "允许",
            "禁止(不发送任何消息)",
            "合并为一条消息",
            "1",
            "2",
            "3",
            "4",
            "5",
            "全部拆成单独消息",
        ],
    ),
    "CommandSemaphore": GsIntConfig(
        "允许命令并发数量",
        "允许命令同时并发数量, 过高可能挤占CPU",
        25,
        500,
    ),
}
