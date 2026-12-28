from typing import List, TypedDict, NotRequired

from PIL import Image


class PluginSV(TypedDict):
    name: str
    desc: str
    eg: str
    highlight: NotRequired[int]
    icon: NotRequired[Image.Image]
    need_ck: bool
    need_sk: bool
    need_admin: bool


class PluginHelp(TypedDict):
    desc: str
    data: List[PluginSV]
