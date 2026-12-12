"""记忆自助管理：/profile 查看自己的档案，/forget 清空自己被记住的信息。"""

import asyncio

from nonebot import on_command
from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message, MessageEvent
from nonebot.params import CommandArg

from src.shared import group_context, llm, memory
from src.shared.config import plugin_config
from src.shared.utils import send_reply

profile_cmd = on_command("profile", priority=4, block=True)


@profile_cmd.handle()
async def handle_profile(event: MessageEvent, args: Message = CommandArg()):
    if isinstance(event, GroupMessageEvent):
        await profile_cmd.finish("请私聊发送 /profile [群号] 查看档案")
    scope = args.extract_plain_text().strip()
    if scope and not (scope.isdecimal() and len(scope) <= 15 and int(scope) > 0):
        await profile_cmd.finish("用法：/profile [群号]")
    p = await asyncio.to_thread(
        memory.get_profile, event.user_id, 20,
        group_id=int(scope) if scope else None,
    )
    lines = [
        f"你的档案（QQ {p['user_id']}）",
        f"昵称：{p['nickname'] or '（未记录）'}",
        f"对话次数：{p['chat_count']}",
        f"首次互动：{p['first_seen'] or '—'}",
        f"最近互动：{p['last_seen'] or '—'}",
        "",
        f"长期事实（{'群 ' + scope if scope else '私聊'}）：",
        *( [f"- {f}" for f in p["facts"]] or ["（暂无，多聊聊我就会记住）"] ),
    ]
    await send_reply(profile_cmd, event, "\n".join(lines), plugin_config.reply_chunk_chars, quote=False)
    await profile_cmd.finish()


forget_cmd = on_command("forget", priority=4, block=True)


@forget_cmd.handle()
async def handle_forget(event: MessageEvent):
    """完整清除：事实 + 成员档案 + 活跃统计 + 和我的全部对话历史。"""
    await group_context.flush()
    m = await asyncio.to_thread(memory.forget_user, event.user_id)
    sessions, group_lines = llm.forget_user_history(event.user_id)
    total = m["facts"] + m["member"] + m["activity"] + sessions + group_lines
    if total == 0:
        await forget_cmd.finish("本来就没记住你什么，放心 ✓")
    parts = ["已清除关于你的记忆 ✓"]
    if m["facts"]:
        parts.append(f"事实 {m['facts']} 条")
    if m["member"]:
        parts.append("成员档案")
    if m["activity"]:
        parts.append(f"活跃记录 {m['activity']} 条")
    if sessions:
        parts.append(f"对话历史 {sessions} 段")
    if group_lines:
        parts.append(f"群聊缓存 {group_lines} 条")
    await forget_cmd.finish("，".join(parts) + " ✓")
