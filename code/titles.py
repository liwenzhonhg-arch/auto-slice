"""给每章起一个适合短视频的标题初稿（只是初稿，写进“…_标题.txt”，由人工复核修改）。"""


def make_title(c):
    """Generate a title, falling back to the validated chapter title."""
    import time
    from llm import chat
    from llm import ContextLimitError
    from flashrt_client import FlashRTError, ResponseError
    from metrics import record
    started = time.monotonic()

    def validate(r):
        t = r.get("title")
        if isinstance(t, str):
            t = t.strip().strip('“”"')
            if 8 <= len(t) <= 30 and "\n" not in t and "\r" not in t:
                return t
        raise ResponseError("Invalid short-video title")

    prompt = f"""请为一条短视频起一个吸引人的中文标题，用提问或悬念的口吻，优先18到24个字，允许8到30个字。
内容概要：{c['summary']}
章节名：{c['title']}
只输出JSON：{{"title":"..."}}"""
    try:
        return chat(prompt, "你是短视频标题编辑，标题必须忠于内容，不夸大，不编造。",
                    validate=validate, operation="short_title")
    except (FlashRTError, ContextLimitError) as exc:
        title = c.get("title")
        if not isinstance(title, str) or not title.strip() or len(title.strip()) > 80:
            raise ValueError("Invalid chapter title for fallback") from exc
        record("title_fallback", reason=str(exc), chapter=c.get("idx"), elapsed_seconds=time.monotonic()-started)
        return title.strip()
