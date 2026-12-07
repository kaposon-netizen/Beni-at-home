"""Shared policy for sending conversation text outside the Mac."""
import re
import unicodedata

SECRETS = re.compile(
    r'(?i)(?:\b(?:bearer\s+|sk-|(?:api[_ -]?key|token|password|psk|secret)\s*[:=]\s*)[A-Za-z0-9._~+\-/=]{8,}'
    r'|"(?:api[_ -]?key|token|password|psk|secret|access_token)"\s*:\s*"[^"]{4,}")'
)
PRIVATE_SPEECH = re.compile(
    r"密码|驗證碼|验证码|身份[證证]|[銀银]行卡|"
    r"住址|[門门]牌|(?:我|我们|我們)(?:姓|叫|住在|的(?:姓名|地址|联系方式|聯絡方式|電話|电话|手机号|手機號))|"
    r"(?:省|市|区|區|县|縣).{1,32}(?:街|路|小区|小區).{1,20}(?:号|號|栋|棟|室)|"
    r"(?:[+＋]?\d[\s-]?){7,}|[零〇一二三四五六七八九幺]{7,}|"
    r"[A-Za-z0-9_.+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|"
    r"\b(?:address|phone number|cell phone|mobile number|password|verification code|social security|ssn|"
    r"credit card|bank card|passport number|driver'?s license|api[ _-]?key|bearer|"
    r"(?:i|we) live at|(?:my|our) (?:full )?name is)\b",
    re.IGNORECASE,
)


def private_voice_text(text):
    return bool(PRIVATE_SPEECH.search(text) or SECRETS.search(text))


LOCAL_CONTEXT = re.compile(
    r"家[里裡人庭]|[檔档]案|[記记]住|我的|哥哥|姐姐|弟弟|妹妹|[媽妈][媽妈]|爸爸|"
    r"房[間间]|[鏡镜][頭头]|拍[攝摄照]|[聲声][紋纹]|人[臉脸]|待[辦办]|住址|[電电][話话]|"
    r"密[碼码]|定位|[電电]量|[驗验][證证][碼码]|身份[證证]|[銀银]行卡|剛才|刚才|你[說说]的|上[个個]回答|"
    r"\b(?:family memories|remember that i|my (?:address|password|phone number|to-do list|todos?|profile|room|camera|voiceprint|face)|"
    r"what you just said|previous answer|api key)\b", re.IGNORECASE
)
VOICE_PRIVATE_CONTEXT = re.compile(
    r"我(?:的|叫|姓|住在|今年|是.{0,8}岁)|你的?家|家中|家长|住在哪|门牌|手机|联系人|"
    r"名字是|姓名|私密|隐私|身份证|截图|照片|[0-9]{7,}|[A-Za-z0-9_.+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|"
    r"\b(?:i am \d{1,2} years old|where do (?:i|we) live|my (?:surname|last name|contact|photo|screenshot|private))\b",
    re.IGNORECASE,
)


HOUSEHOLD_DETAILS = re.compile(
    r"孩子|[儿兒]子|女[儿兒]|[宝寶][宝寶]|[爷爺][爷爺]|奶奶|外公|外婆|学校|學校|班[级級]|"
    r"年[级級]|班主任|老[师師]|同[学學]|病[历歷]|[药藥]|[医醫]院|地址|[门門]禁|生日|"
    r"我[们們]?家|[发發]烧|放[学學]|[车車]牌|[护護]照|"
    r"\b(?:my|our) (?:son|daughter|child|children|kids?|baby|brother|sister|mom|mother|dad|father|"
    r"grandpa|grandma|grandfather|grandmother|school|kindergarten|class|grade|teacher|classmate|"
    r"home|house|apartment|doctor|hospital|medication|license plate|passport)\b|"
    r"\b(?:passcode|door code|access code|medical record|street address|home address|birthday)\b", re.I)


def private_context(text):
    if not isinstance(text, str) or not text.strip():
        return True
    normalized = unicodedata.normalize("NFKC", text)
    normalized = "".join(c for c in normalized if unicodedata.category(c) != "Cf")
    return private_voice_text(normalized) or any(pattern.search(normalized) for pattern in (LOCAL_CONTEXT, VOICE_PRIVATE_CONTEXT, HOUSEHOLD_DETAILS))


# Free-form statements and unclassified input stay on the Mac. These forms cover
# public knowledge, explanations, comparisons, and creative requests.
PUBLIC_REQUEST = re.compile(
    r"为[什甚]么|為什麼|怎么|怎麼|如何|什么是|什麼是|是什么|是什麼|有哪些|有什[么麼]|"
    r"(?:解[释釋]|科普|[讲講]解|分析|比[较較]|推[导導]|[证證]明|介[绍紹]|[对對]比|原理|形成)|"
    r"(?:[讲講说說写寫编編想]个?|[说說讲講写寫编編想]一[个個]).{0,20}(?:故事|童[话話]|游[戏戲]|玩法|谜[语語]|[诗詩])|"
    r"\b(?:what (?:is|are|makes)|why (?:is|are|do|does)|how (?:do|does|can|to)|"
    r"explain|compare|derive|prove|tell (?:me )?a story)\b", re.I)
PUBLIC_FOLLOW_UP = re.compile(
    r"^(?:再[给給]我一[个個]主意|再[讲講说說]一[个個]|接[着著][说說]|[继繼][续續]|[还還]有呢|"
    r"tell me more|another example)[。？！?!. ]*$", re.I)


def cloud_question_allowed(text, has_public_history=False):
    return (not private_context(text)
            and bool(PUBLIC_REQUEST.search(text) or (has_public_history and PUBLIC_FOLLOW_UP.fullmatch(text))))
