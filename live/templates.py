"""自动弹幕文案池（洗牌池）。★ 所有文案硬上限 40 字。"""
import random
import threading

MAX_LEN = 40  # ★ 全局文案上限（字符数）


class _ShufflePool:
    __slots__ = ("_items", "_pool", "_lock")

    def __init__(self, items):
        self._items = tuple(items)
        self._pool = []
        self._lock = threading.Lock()

    def pick(self):
        with self._lock:
            if not self._pool:
                self._pool = list(self._items)
                random.shuffle(self._pool)
            return self._pool.pop()

    def __len__(self):
        return len(self._items)


_GIFT_THANKS = [
    "哇{uname}的{gift}！老板大气~",
    "{uname}太豪了，依依看呆了",
    "感谢{uname}的{gift}，主播开心~",
    "mua~{uname}的{gift}依依也想要",
    "{uname}老板出手就是不一样~",
    "羡慕{uname}！送{gift}好帅",
    "{uname}的{gift}收到啦，谢谢老板~",
    "啧啧{uname}这{gift}，依依佩服",
    "{uname}太强了，主播快看看~",
    "哇哦{gift}！{uname}好大方qwq",
    "感谢{uname}投喂主播{gift}~",
    "{uname}这波{gift}刷得漂亮！",
    "{uname}老板又双叒叕出手了",
    "依依也好想送{gift}，可惜没钱qwq",
    "{uname}送的{gift}好好看！",
    "{uname}大气！依依也要学~",
    "又是{uname}！感谢{gift}~",
    "{uname}这个{gift}好有排面",
    "主播看！{uname}送{gift}了~",
    "感谢{uname}老板，{gift}收到~",
    "{uname}每天都来宠主播呀",
    "{uname}的{gift}好眼熟qwq",
    "羡慕{uname}，依依囊中羞涩",
    "哦哦！{uname}送{gift}啦~",
    "{uname}真会选，{gift}好可爱",
    "{gift}！{uname}老板出手了",
    "{uname}真爱了，送{gift}~",
    "感谢{uname}，依依帮你喊666",
    "{uname}送{gift}，主播笑开花了",
    "{uname}的{gift}，依依看着眼馋",
    "老板{gift}！依依也想收qwq",
    "{uname}大气，依依跟你混了",
    "好耶！{uname}的{gift}来了",
    "{uname}这是要把主播宠上天",
    "感谢{uname}，依依比个心♡",
    "{uname}的{gift}，依依先羡慕为敬",
    "{uname}送{gift}，主播一定超开心",
    "哇！{uname}又送{gift}了~",
    "{uname}这是真粉啊，{gift}~",
    "谢谢{uname}让主播开心~",
]

# ★ 短文案池：长文案放不下时降级用
_GIFT_THANKS_SHORT = [
    "谢谢{uname}~",
    "{uname}大气！",
    "谢{uname}的礼物~",
    "{uname}真好~",
    "感谢{uname}！",
    "{uname}送暖啦~",
    "谢老板{uname}~",
    "哇{uname}！",
    "{uname}来了~",
    "谢谢{uname}的{gift}",
    "{gift}谢{uname}~",
    "谢{uname}送{gift}",
    "{uname}爱你哦~",
    "谢啦{uname}~",
]

_GUARD_REMINDERS = [
    "上舰长可以进粉丝群哦~",
    "想更近一步？来上舰长吧！",
    "舰长福利多多，快来上舰~",
    "还没上舰的小伙伴考虑一下？",
    "上个舰长就是一家人啦！",
    "求舰长！求舰长！",
    "开个舰长支持一下主播吧~",
    "心动不如行动，舰长等你！",
    "上舰解锁专属表情包哦~",
    "舰长会有专属欢迎语的！",
    "想被主播喊名字吗？上舰吧~",
    "舰长专属弹幕颜色了解一下~",
    "开舰长会有特别的惊喜哦~",
    "上舰=被主播记住你！",
    "舰长们都在等你加入呢~",
    "每天来看直播，不如上个舰吧~",
    "舰长福利：专属表情、粉丝牌~",
    "想跟主播更亲近？上舰~",
    "上舰的每一天都是好日子~",
    "舰长专属，了解一下？",
    "求个舰长，主播会更努力哦~",
    "小舰长，快回家~",
]

_MEDAL_REQUESTS = [
    "来领个灯牌呀",
    "点个灯牌支持主播呗",
    "领灯牌送依依一个抱抱",
    "灯牌领一下嘛~",
    "求个灯牌，主播会开心",
    "上个灯牌一起玩~",
    "领灯牌不迷路~",
    "快来点亮灯牌呀",
    "灯牌领了就是自己人",
    "领灯牌送一朵小花✿",
    "点亮灯牌一起玩qwq",
    "领个灯牌嘛，求求了~",
    "点个灯牌陪你玩~",
    "求灯牌，一起看直播",
    "给主播点个灯牌呗~",
    "灯牌点亮，主播开心",
    "领灯牌交个朋友~",
    "点亮灯牌天天见~",
    "灯牌亮起来嘛~",
    "领灯牌，做朋友qwq",
    "新朋友来领个灯牌呗~",
    "求个粉丝团灯牌~",
    "领个灯牌不迷路~",
    "欢迎新人，领个灯牌~",
    "家人们领个灯牌呀qwq",
    "求灯牌！求灯牌！",
    "领灯牌一起玩嘛~",
    "点个灯牌支持一下~",
    "灯牌点亮不迷路~",
    "新人领个灯牌呀♡",
    "领个灯牌就是自己人啦",
    "灯牌领一下，主播会开心~",
    "家人们点个灯牌嘛~",
    "求个灯牌，做个朋友~",
    "点灯牌，看直播不迷路~",
    "灯牌，走一个？",
    "求灯牌qwq",
    "灯牌点亮，一起玩呀~",
    "新朋友点个灯牌呗~",
    "给主播点个灯牌嘛qwq",
]

_GUARD_WELCOME_THANKS = [
    "欢迎加入{role}！依依给老板捏肩~",
    "上{role}啦，主播快看看！",
    "哇！成为{role}了，欢迎欢迎~",
    "欢迎新{role}！主播要开心死了",
    "老板上{role}了，依依撒花✿",
    "感谢成为{role}，主播加油！",
    "{role}驾到！欢迎欢迎~",
    "恭喜加入{role}！一家人啦",
    "上{role}了，依依好羡慕qwq",
    "欢迎加入{role}！自己人了",
    "好耶！加入{role}军团~",
    "成为{role}啦，谢谢老板！",
    "哇哦上{role}了，快欢迎~",
    "感谢{role}，主播会努力的！",
    "欢迎！{role}专属欢迎语~",
    "上{role}了，依依比个心♡",
    "热烈欢迎新{role}~",
    "老板上{role}，主播感动了",
    "谢谢{role}，送你一朵小花✿",
    "欢迎！{role}队伍壮大啦~",
]

_ENTER_WELCOME_THANKS = [
    "欢迎来到直播间~",
    "来啦，欢迎欢迎qwq",
    "哇！来了，主播快看看",
    "欢迎，依依给你比个心♡",
    "进场啦，撒花✿",
    "欢迎新朋友~",
    "你好呀，欢迎来到直播间",
    "欢迎！坐坐坐~",
    "来了，直播间更热闹啦",
    "欢迎，随便坐别客气~",
    "来啦！依依好开心",
    "欢迎，来了就是朋友~",
    "进场，主播欢迎~",
    "欢迎，今天也要开心哦",
    "你好，欢迎光临~",
    "欢迎！依依给你递茶~",
    "来啦，一起看直播吧~",
    "欢迎，主播等你很久了",
    "进场啦，依依欢迎~",
    "欢迎，祝你今天好运~",
    "来了来了，欢迎~",
    "欢迎，主播这里热闹着呢",
    "你好，依依欢迎你~",
    "欢迎！一起玩呀qwq",
    "进门啦，欢迎欢迎~",
]

_GIFT_POOL = _ShufflePool(_GIFT_THANKS)
_GIFT_POOL_SHORT = _ShufflePool(_GIFT_THANKS_SHORT)
_GUARD_POOL = _ShufflePool(_GUARD_REMINDERS)
_MEDAL_POOL = _ShufflePool(_MEDAL_REQUESTS)
_GUARD_WELCOME_POOL = _ShufflePool(_GUARD_WELCOME_THANKS)
_ENTER_WELCOME_POOL = _ShufflePool(_ENTER_WELCOME_THANKS)


def _pick_template(pool, **kwargs):
    tpl = pool.pick()
    try:
        return tpl.format(**kwargs)
    except (KeyError, IndexError, ValueError):
        return tpl


def fit_text(text, max_len=MAX_LEN):
    """★ 硬保证返回长度 ≤ max_len 字符。
    超长时按 max_len 截断，并去掉尾部半个标点，避免难看。
    """
    text = (text or "").strip()
    if len(text) <= max_len:
        return text
    cut = text[:max_len]
    cut = cut.rstrip("，,。.！!~～…:：;；、·- ")
    return cut or text[:max_len]


def pick_gift_thanks(uname, gift="", num=1, max_len=MAX_LEN):
    """★ 礼物感谢文案：保证「有文案、≤ max_len 字、尽量不截坏 uname」。
    顺序：全名长池 → 全名短池 → 逐级缩短 uname/gift 再试 → 极简兜底。
    """
    uname = (uname or "").strip() or "老板"
    gift = (gift or "礼物").strip() or "礼物"
    try:
        num = int(num or 1)
    except Exception:
        num = 1
    if num <= 0:
        num = 1
    gift_desc = f"{gift}x{num}" if num > 1 else gift

    # (uname上限, gift上限)；None 表示不截
    levels = ((None, None), (20, 20), (16, 16), (12, 12),
              (10, 8), (8, 6), (6, 4), (4, 2), (2, 1))

    for u_lim, g_lim in levels:
        su = uname if u_lim is None or len(uname) <= u_lim else uname[:u_lim]
        sg = (gift_desc if g_lim is None or len(gift_desc) <= g_lim
              else gift_desc[:g_lim])
        for pool in (_GIFT_POOL, _GIFT_POOL_SHORT):
            for _ in range(max(1, len(pool))):
                tpl = pool.pick()
                try:
                    text = tpl.format(uname=su, gift=sg, num=num)
                except Exception:
                    continue
                text = (text or "").strip()
                if 0 < len(text) <= max_len:
                    return text

    # 极简兜底：只提名字
    for un in (30, 20, 12, 8, 4, 2, 1):
        su = uname[:un] if len(uname) > un else uname
        for fmt in ("谢谢{uname}~", "{uname}大气！", "感谢{uname}",
                    "{uname}来了~"):
            t = fmt.format(uname=su).strip()
            if 0 < len(t) <= max_len:
                return t
    return fit_text("谢谢老板~", max_len)
