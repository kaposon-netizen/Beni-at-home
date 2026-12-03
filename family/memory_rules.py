"""Deterministic memory ownership/recall rules, independent of model guesses."""
import re


def explicit_memory(text):
    text=text.strip()
    if text.startswith(('记住：','记住:')):
        content=text[3:].strip()
        return ('preference',content[:400]) if content else None
    if any(mark in text for mark in ('?','？')) or re.search(r'(吗|呢)[。！!]?$',text):
        return None
    if re.search(r'喜欢什么|喜欢啥|什么爱好|爱好是什么|是不是|有没有',text):
        return None
    if re.fullmatch(r'(?:今天|昨天|明天|现在)?(?:是|到)?(?:星期几|周几|几号|几点|哪天)(?:了|啊|呀)?[。！!]?',text):
        return None
    if re.match(r'^(?:我(?:最近|现在|最)?(?:很)?(?:喜欢|不喜欢|爱)|我的爱好是|我对.+感兴趣)',text):
        return ('interest',text[:400])
    if re.match(r'^(?:今天|昨天|上周).+',text) and not re.match(r'^(?:今天|昨天|上周)\s*(?:请|帮我|能不能)',text):
        return ('episode',text[:400])
    return None


def factual_recall(text,memories):
    if text.strip().startswith(('记住：','记住:')):
        return None
    question=any(word in text for word in ('记得','知道','什么','啥','？','?'))
    interest=question and re.search(r'我的(?:爱好|喜好|偏好)|我(?:最|最近|现在)?喜欢|我.*最爱|喜欢做什么',text)
    episode=any(word in text for word in ('记得','知道')) and '我' in text and any(word in text for word in ('上次','以前','过去','昨天','上周'))
    if not interest and not episode:return None
    kinds=('interest','preference') if interest else ('episode',)
    facts=[m for m in memories if m.get('child_id') != 'family' and m.get('kind') in kinds
           and m.get('confirmed') and m.get('source') in ('parent_set','child_said')]
    if not facts:
        return '我还不知道你的爱好呢。你愿意告诉我吗？' if interest else '这件事我还没有记下来。你愿意再讲给我听吗？'
    return '我们记下过：'+ '；'.join('“'+m['text'][:120]+'”' for m in facts[:3])+'。'


def family_memory_question(text):
    subject = re.search(r"(家庭记忆|家庭约定|家里.{0,8}(习惯|约定|记忆|往事)|全家.{0,8}(约定|记忆|往事)|我们的家.{0,5}(约定|记忆))", text)
    return bool(subject and re.search(r"什么|哪些|记得|有啥|知道|说说|告诉我|回顾|查一下|[？?]", text))


def family_recall(text, memories):
    if not family_memory_question(text):
        return None
    kinds = ("guidance", "preference") if any(term in text for term in ("约定", "习惯")) else (
        ("episode",) if "往事" in text else ("guidance", "preference", "episode"))
    records = [m["text"][:120].rstrip("。？！") for m in memories if m.get("child_id") == "family"
               and m.get("confirmed") and m.get("kind") in kinds]
    return "我记得，" + "。".join(records[:3]) + "。" if records else "这类家庭记忆还没有记录。"


def pending_todo_reply(text, todos):
    query = text.strip().rstrip("？?。！!")
    if query not in ("我的待办", "查一下我的待办", "我有什么待办", "我还有什么待办", "我有哪些待办", "我还有哪些待办",
                     "手头还有哪些事没做完"):
        return None
    pending = [item["text"] for item in todos if not item["done"]]
    if not pending:
        return "你现在没有未完成的待办。"
    items = "、".join(f"“{text[:120]}”" for text in pending[:3])
    if len(pending) > 3:
        items += f"，另外还有 {len(pending)-3} 项"
    return f"你还有 {len(pending)} 项待办，{items}。"
