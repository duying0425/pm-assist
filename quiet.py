"""无感支持：哪些项目、哪些人用「只和一个助手打交道」的方式，以及每天最多问几件。

本人在私聊里亲口说的直接记下、可以撤回（candidates.direct_changes）；会议按参会人直接归项目（routing.people_mode）。

打开 ``quiet_support`` 的项目，后台功能（洗盘、待审建议、建档问题、会议分拣、到期提醒……）不再各自给 PM 发消息，
都交到定时消息（briefing.py）这一个出口，由它挑选、合并、限量。没打开的项目一切照旧。

这里只有开关和判断，不依赖发消息的模块，谁都可以引用。
"""
from __future__ import annotations

import access
import db
import settings

GROUP = "无感支持"
MODE = settings.define(
    "quiet_support", group=GROUP, label="无感支持", kind="bool", default=False, per_project=True,
    description="打开后，这个项目不再单独发早报、待审建议、建档问题、到期提醒和会议登记回执，改为工作日早上（和下午）"
                "发一条定时消息，只列要紧的事，直接点按钮或回一句就行。后台读资料、会议时，已经记着的事有变化，按「记忆自动更新」的档位"
                "直接改或先问；读到的新事先记着，关键时才问；"
                "PM 私聊里亲口说的直接记下，可以撤回；会议按参会人直接归项目，拿不准的在定时消息里问。")
AFTERNOON_HOUR = settings.define(
    "quiet_afternoon_hour", group=GROUP, label="下午那条几点起发", kind="int", default=15, minimum=10, maximum=20,
    unit="点", description="项目档案还不齐时下午再发一条；早上那条的时间用「待办提醒」里的设置。没有要说的不发。")
ITEMS = {
    "building": settings.define(
        "quiet_items_building", group=GROUP, label="每天最多问几件（档案不到一半）", kind="int", default=8, minimum=1,
        maximum=20, unit="件", per_project=True, description="启动清单完成比例低于 50% 的项目，早上、下午两条合计，以补档案为主。"),
    "filling": settings.define(
        "quiet_items_filling", group=GROUP, label="每天最多问几件（档案过半）", kind="int", default=6, minimum=1,
        maximum=20, unit="件", per_project=True, description="完成比例 50% 到 79% 的项目，早上、下午两条合计。"),
    "steady": settings.define(
        "quiet_items_steady", group=GROUP, label="每天最多问几件（档案齐了）", kind="int", default=4, minimum=1,
        maximum=20, unit="件", per_project=True, description="完成比例 80% 及以上的项目，只有早上一条，只问要紧的事。"),
}

JUDGE_CALLS = settings.define(
    "track_daily_calls", group=GROUP, label="判断做没做完的调用次数", kind="int", default=5, minimum=0, maximum=100,
    unit="次", per_project=True,
    description="每个项目每天留几次模型调用，判断工作区里新出现的文件是不是某件事的成果（tracking.py），从资料吸收的每日调用"
                "上限里扣。0 表示只用规则。")


ROOMIER = 3     # 后台读资料、整理时，一次最多输出多少，放宽到平常设置的几倍


def output_limit(project: str | None, usual: int) -> int:
    """一次调用最多输出多少 token。模型先想再写，想的过程也算在里面：读得多时光想就用完了，答案一个字都出不来。"""
    return usual * ROOMIER if enabled(project) else usual


def enabled(project: str | None) -> bool:
    """这个项目用不用无感支持。"""
    return bool(project) and not access.is_unbound(project) and bool(MODE.get(project=project))


def projects_of(user: dict | None) -> list[str]:
    """这个人负责的、打开了无感支持的项目。"""
    return [name for name in access.projects_of(user) if enabled(name)] if access.is_active_staff(user) else []


def person(open_id: str) -> bool:
    """这个人的消息走不走定时消息这一个出口：负责的项目里有一个打开了就算，免得同一个人收到两套。"""
    return bool(projects_of(db.get_user(open_id) if open_id else None))


def stage(percent: int) -> str:
    """项目档案的成熟度分三档，决定一天发几条、问几件。percent 是启动清单完成比例。"""
    return "building" if percent < 50 else "filling" if percent < 80 else "steady"


def daily_items(project: str, percent: int) -> int:
    return ITEMS[stage(percent)].get(project=project)


# 只有做这个系统的人才懂的词，不出现在给 PM 的消息里（别的模块写好的句子带了这些词时，那句不用）
JARGON = ("洗盘", "待审建议", "入库", "收件箱", "吸收", "分拣", "台账", "试用期", "采纳率", "就绪度", "基线", "启动清单")


def plain(text: str) -> bool:
    """这句话可以原样给 PM 看。"""
    return not any(word in (text or "") for word in JARGON)


_SAID = (("待审建议卡", "卡片"), ("待审建议", "等你确认的事"), ("收件箱", "等你确认的事"), ("已入库", "记下了"), ("未入库", "没记成"),
         ("点「入库」", "点「记下来」"), ("入库", "记下来"), ("台账", "清单"), ("洗盘", "整理"), ("分拣", "归类"), ("吸收", "读"))


def soften(text: str) -> str:
    """别处写好的一句话（结果提示、出错原因）换成平常的说法，再给 PM 看。"""
    for word, said in _SAID:
        text = text.replace(word, said)
    return text
