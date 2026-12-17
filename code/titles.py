"""给每章起一个适合短视频的标题初稿（只是初稿，写进“…_标题.txt”，由人工复核修改）。"""


def make_title(c):
    """Generate a short-video title and surface invalid model responses."""
    from llm import chat
    from flashrt_client import ResponseError
    r = chat(f"""请为一条短视频起一个吸引人的中文标题，用提问或悬念的口吻，18到24个字，不要标点以外的符号。
内容概要：{c['summary']}
章节名：{c['title']}
只输出JSON：{{"title":"..."}}""", "你是短视频标题编辑，标题必须忠于内容，不夸大，不编造。")
    t = r.get("title")
    if isinstance(t, str) and 8 <= len(t.strip().strip('“”"')) <= 30:
        return t.strip().strip('“”"')
    raise ResponseError("Invalid short-video title")
