"""答复里说「记下了」「发了卡片」算不算数：只看说法，这一轮实际做了什么由调用方对照。

用在两处：模型写完答复、这一轮却什么都没提交时，`agent.run_loop` 退回去让它补交或改口（`this_turn`）；
补不回来的，`chat.run` 在答复前面加一句「这次什么都没有改」（`written`、`carded`）。
"""
from __future__ import annotations

import re

# Only first-person claims that the assistant itself wrote something; quoted material ("会议已确认") is not a claim.
_WROTE = re.compile(
    r"(我|已经?)(为你|帮你)?(记录|保存|写入|录入|存档|收录)(好|了|下来)|已(为你|帮你)(记录|保存|更新|写入|添加)"
    r"|已经?(写入|录入|存入|补?记到|补?记入|补?记进|写进|补进|加进)[^。；，：！？\n]{0,10}(台账|系统|数据库|档案|项目[中里])|我会记住")
_KEPT = re.compile(r"已稳定记录|系统中已|已在系统")       # 说的可能是以前就记着的

# 答复第一句就说「记下了」「已记下：」「我已经把这两项记下来了」「已把那条关掉」。
# 真实模型的写法很散（见 tests/test_quiet_talk.py 里的样本），所以动词给全：要么带「已」，要么带「了」。
_LEAD = r"^\W*(好的?|行|嗯|收到|明白|没问题|可以|OK)?\W*"
_WHAT = r"(我|这\S{0,6}|[一两二三四五六七八九十\d]+[件条项个])?"
_HOW = r"(都|也|刚刚?|就|先|另外|一并|全部|分别|按[^。！？\n，：]{1,12})*"
_FOR = r"(帮你|给你|为你|替你)?((把|将)[^。！？\n]{1,40}?)?(都|也|分别)?"
_DO = (r"(补?记(下|上|录|好|入|到|为|成|进|在)|登记|补?写(入|进|到)|录入|存(入|下|进|档)|保存|收录|更新|添加|加(上|入|好|到|进)"
       r"|补(上|进|充|到)|关(掉|闭|上)|改(好|成|为|到|掉)|标(为|成|记)|作废|撤回|删(掉|除))")
_SAID = re.compile(rf"{_LEAD}{_WHAT}{_HOW}(已经?{_HOW}{_FOR}{_DO}(?!的|过)|{_FOR}{_DO}(下来|好)?(了|来了))", re.I)

# 「已发出三张待审建议卡」「确认卡已经发出」「我准备了待确认的卡片」
_CARD = r"(建议卡|审核卡|确认卡|人员卡|待办卡|卡片|张卡)"
_CARDED = re.compile(rf"(已经?(为你|给你|帮你)?(发出|发了|发送|生成|提交|弹出|准备好)|(发|发出|发送|准备好?|整理好?|生成|提交|弹出)了)"
                     rf"[^。；！？，\n]{{0,12}}{_CARD}"
                     rf"|{_CARD}[^。；！？，\n]{{0,4}}已经?(发出|发送|发给|生成|弹出)")


def _points_to_command(text: str) -> bool:
    return any(line.strip().startswith(("/todo", "/risk", "/admin")) for line in text.splitlines())


def written(text: str, *, plain: bool = False) -> bool:
    """说了已经写进台账。plain：无感支持的项目，答复开头的「记下了」也算。"""
    return not _points_to_command(text) and bool(
        _WROTE.search(text) or _KEPT.search(text) or plain and _SAID.search(text))


def carded(text: str) -> bool:
    """说了已经发出卡片。"""
    return bool(_CARDED.search(text))


def this_turn(text: str) -> bool:
    """说的是这一轮刚做的事：记下了、改好了、发了卡片。「系统中已有」这类说以前的不算。"""
    return carded(text) or not _points_to_command(text) and bool(_WROTE.search(text) or _SAID.search(text))
