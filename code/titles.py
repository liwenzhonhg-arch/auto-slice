"""给每章起一个适合短视频的标题初稿（只是初稿，写进“…_标题.txt”，由人工复核修改）。"""


def make_title(c):
    """提问/悬念口吻，18~24字。模型不可用或结果不合格时退回章节名。"""
    try:
        from llm import chat
        r = chat(f"""请为一条短视频起一个吸引人的中文标题，用提问或悬念的口吻，18到24个字，不要标点以外的符号。
内容概要：{c['summary']}
章节名：{c['title']}
只输出JSON：{{"title":"..."}}""", "你是短视频标题编辑，标题必须忠于内容，不夸大，不编造。")
        t = str(r.get("title", "")).strip().strip("“”\"")
        if 8 <= len(t) <= 30:
            return t
    except Exception as e:
        print("  标题生成失败，使用章节名：", type(e).__name__, flush=True)
    return c["title"]
