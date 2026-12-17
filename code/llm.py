import json, urllib.request
import config
URL, MODEL = config.OLLAMA_URL + "/api/chat", config.LLM_MODEL
def chat(prompt, system="", json_mode=True, num_ctx=8192, timeout=600):
    body = {"model": MODEL, "stream": False, "think": False,
            "options": {"temperature": 0, "num_ctx": num_ctx},
            "messages": ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]}
    if json_mode: body["format"] = "json"
    req = urllib.request.Request(URL, json.dumps(body).encode(), {"Content-Type": "application/json"})
    out = json.loads(urllib.request.urlopen(req, timeout=timeout).read())["message"]["content"]
    return json.loads(out) if json_mode else out
