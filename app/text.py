"""与配置、会话状态无关的纯文本小工具。"""


def truncate_middle(text: str, limit: int) -> str:
    """超长文本保留开头和结尾，中间换成一句省略说明。

    limit 是保留的字符数（不含说明本身），头尾各分一半：工具输出、网页正文、日志里
    结论和错误常常在末尾，只留开头会把最要紧的部分丢掉。

    说明里写明省略了多少字符、原文共多少字符，模型据此知道中间缺了一截，
    需要时可以用 offset 分页 / 缩小范围重新取。
    """
    if limit < 1:
        raise ValueError("limit 必须是正整数")
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    omitted = len(text) - limit
    tail_text = text[-tail:] if tail else ""
    return (
        f"{text[:head]}"
        f"…（中间已截断，省略 {omitted} 字符 / 共 {len(text)} 字符）…"
        f"{tail_text}"
    )
