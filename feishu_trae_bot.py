"""飞书消息 → 本机 traecli → 回复到飞书话题的独立机器人。

飞书长连接收到白名单用户的消息后，在 workspace 目录调用 traecli exec（只读沙盒），
把回答回复到原消息的话题里；同一话题里追问时用 resume 接着上一轮上下文。
模型、MCP 工具都用 traecli 自己的配置，MCP 工具的免审批放行写在 traecli 的 profile 里。

启动：python feishu_trae_bot.py
自检：python feishu_trae_bot.py --check "你的问题"    只跑 traecli 这一段，不连飞书
"""

import argparse
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")
SESSIONS_FILE = os.path.join(BASE_DIR, "sessions.json")
# 单张卡片 markdown 的字节上限，留出余量避免超过飞书卡片大小限制
CARD_CHUNK_BYTES = 12000


def load_env_file(path: str) -> dict:
    """读取 KEY=VALUE 格式的 .env 文件，忽略空行和注释。"""
    values = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return values


arg_parser = argparse.ArgumentParser(description="飞书 → 本机 traecli 机器人")
arg_parser.add_argument("--check", nargs="?", const="只回复两个字：收到", help="不连飞书，只跑一次 traecli 验证配置")
ARGS = arg_parser.parse_args()

# 配置写在同目录的 .env，同名环境变量可以覆盖（临时换 profile 做测试时不用改文件）
SETTING_KEYS = ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "ALLOW_OPEN_IDS", "TRAECLI_BIN", "TRAE_PROFILE", "TRAE_MODEL",
                "WORKDIR", "TIMEOUT_SECONDS", "ACK_REPLY", "ERROR_REPLY", "TIMEOUT_REPLY")
file_values = load_env_file(ENV_FILE)
ENV = {key: os.environ.get(key) or file_values.get(key, "") for key in SETTING_KEYS}
APP_ID = ENV["FEISHU_APP_ID"]
APP_SECRET = ENV["FEISHU_APP_SECRET"]
# 只响应这些 open_id 发来的消息，逗号分隔
ALLOW_OPEN_IDS = {v.strip() for v in ENV["ALLOW_OPEN_IDS"].split(",") if v.strip()}
# traecli.cmd 只是一层转发，直接调 traex.exe，超时的时候才能把真正的进程杀掉
TRAECLI = (
    ENV["TRAECLI_BIN"].strip()
    or os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "TraeCLI", "bin", "traex.exe")
)
# traecli 的配置 profile：~/.trae/<名称>.traecli.toml，里面放 MCP 工具免审批等只给机器人用的设置；留空则不用 profile
TRAE_PROFILE = ENV["TRAE_PROFILE"].strip() or "feishu-bot"
TRAE_MODEL = ENV["TRAE_MODEL"].strip()
WORKDIR = os.path.join(BASE_DIR, ENV["WORKDIR"].strip() or "workspace")
TIMEOUT_SECONDS = int(ENV["TIMEOUT_SECONDS"] or 900)
ACK_REPLY = ENV["ACK_REPLY"] or "收到，正在处理…"
ERROR_REPLY = ENV["ERROR_REPLY"] or "处理出错了，请稍后再试。"
TIMEOUT_REPLY = ENV["TIMEOUT_REPLY"] or f"处理超过 {TIMEOUT_SECONDS // 60} 分钟仍未完成。"
# 回复前遮掉像凭证的内容，以及飞书 App Secret 的原值
SECRET_PATTERNS = [
    (re.compile(r"(?i)(cookie\s*:\s*)[^'\"\n]+"), r"\1***"),
    (re.compile(r"(?i)((?:token|authorization|password|secret|jsessionid)[\w-]*['\"]?\s*[:=]\s*['\"]?)(?:bearer\s+)?(?!\d+\b)[^\s,;'\"]+"), r"\1***"),
    (re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+"), "***"),
]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("feishu-trae-bot")


class TraeTimeout(RuntimeError):
    """traecli 超过时限，没有给出回答。"""


# ---- traecli ----

def run_traecli(prompt: str, resume_thread_id: str = "") -> dict:
    """在 WORKDIR 跑一次 traecli exec，问题走 stdin。返回 answer / thread_id / tools / usage。"""
    os.makedirs(WORKDIR, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp_dir:
        answer_path = os.path.join(tmp_dir, "answer.txt")
        cmd = [TRAECLI, "exec", "--json", "--skip-git-repo-check", "-s", "danger-full-access", "-C", WORKDIR, "-o", answer_path]
        if TRAE_PROFILE:
            cmd += ["-p", TRAE_PROFILE]
        if TRAE_MODEL:
            cmd += ["-m", TRAE_MODEL]
        # 同一话题的追问接回原会话；"-" 表示问题从 stdin 读，避开命令行长度和转义问题
        cmd += ["resume", resume_thread_id, "-"] if resume_thread_id else ["-"]
        log.info("Trae started, resume=%s, prompt=%s", bool(resume_thread_id), prompt[:80])
        started = time.time()
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=WORKDIR)
        try:
            # traecli 的 stderr 很啰嗦，用 communicate 一次收完，避免管道被写满卡死
            stdout, stderr = proc.communicate(input=prompt.encode("utf-8"), timeout=TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise TraeTimeout(f"traecli timed out after {TIMEOUT_SECONDS}s") from None
        result = parse_events(stdout.decode("utf-8", "replace"))
        try:
            with open(answer_path, encoding="utf-8") as f:
                result["answer"] = f.read().strip() or result["answer"]
        except OSError:
            pass
    result["elapsed"] = round(time.time() - started, 1)
    if not result["answer"]:
        error = result.pop("error") or error_tail(stderr.decode("utf-8", "replace"))
        raise RuntimeError(f"traecli exit={proc.returncode}; {error}")
    return result


def parse_events(stdout: str) -> dict:
    """解析 --json 事件流：会话 id、最后一条回答、调用过的工具、报错。"""
    result = {"answer": "", "thread_id": "", "tools": [], "usage": {}, "error": ""}
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        etype = event.get("type")
        item = event.get("item") or {}
        if etype == "thread.started":
            result["thread_id"] = event.get("thread_id", "")
        elif etype == "item.completed":
            if item.get("type") == "agent_message":
                result["answer"] = (item.get("text") or "").strip()
            elif item.get("type") == "mcp_tool_call":
                result["tools"].append(f"{item.get('server')}.{item.get('tool')}" + ("" if item.get("error") is None else "(失败)"))
        elif etype in ("error", "turn.failed"):
            result["error"] = str(event.get("message") or event.get("error") or event)[:300]
        elif etype == "turn.completed":
            result["usage"] = event.get("usage") or {}
    return result


def error_tail(stderr: str) -> str:
    """取 stderr 里的报错行，没有就取末尾。"""
    lines = [line for line in stderr.splitlines() if " ERROR " in line or line.startswith("Error") or " WARN " in line]
    return "\n".join(lines[-5:] if lines else stderr.splitlines()[-5:])[-600:]


# ---- 回复内容 ----

def mask(text: str) -> str:
    for pattern, replacement in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    if len(APP_SECRET) >= 6:
        text = text.replace(APP_SECRET, "***")
    return text


def split_answer(text: str, limit: int = CARD_CHUNK_BYTES) -> list:
    """按行切块，每块 UTF-8 不超过 limit 字节；单行过长时硬切。"""
    chunks, buf, size = [], "", 0
    for line in text.splitlines(keepends=True):
        line_size = len(line.encode("utf-8"))
        if size + line_size > limit and buf:
            chunks.append(buf)
            buf, size = "", 0
        while line_size > limit:
            # 按字节截断，不能切在多字节字符中间
            chars = len(line.encode("utf-8")[:limit].decode("utf-8", "ignore"))
            chunks.append(line[:chars])
            line, line_size = line[chars:], line_size - len(line[:chars].encode("utf-8"))
        buf += line
        size += line_size
    if buf:
        chunks.append(buf)
    return chunks or [""]


# ---- 飞书 ----

api_client = None
executor = ThreadPoolExecutor(max_workers=2)
# 飞书可能重复推送同一事件，按 message_id 去重（进程内）
handled_message_ids = OrderedDict()
handled_guard = threading.Lock()
# 话题根消息 id -> traecli 会话 id；同一话题同一时间只跑一个 traecli 进程
sessions = {}
session_locks = {}
session_guard = threading.Lock()
if os.path.isfile(SESSIONS_FILE):
    with open(SESSIONS_FILE, encoding="utf-8") as f:
        sessions = json.load(f)


def save_sessions() -> None:
    tmp_path = SESSIONS_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(sessions, f, ensure_ascii=False, indent=1)
    os.replace(tmp_path, SESSIONS_FILE)


def reply(message_id: str, msg_type: str, content: dict, suffix: str) -> bool:
    """在原消息的话题里回复；uuid 让同一条回复重发时被飞书去重。"""
    import lark_oapi as lark
    from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

    body = (
        ReplyMessageRequestBody.builder()
        .msg_type(msg_type)
        .content(json.dumps(content, ensure_ascii=False))
        .reply_in_thread(True)
        .uuid(f"{suffix}-{message_id}"[:50])
        .build()
    )
    request = ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
    try:
        response = api_client.im.v1.message.reply(request)
    except Exception:
        log.exception("Reply request error, message_id=%s", message_id)
        return False
    if not response.success():
        log.error("Reply failed, message_id=%s, type=%s, code=%s, msg=%s", message_id, msg_type, response.code, response.msg)
        return False
    return True


def reply_answer(message_id: str, answer: str) -> None:
    """卡片里的 markdown 能显示列表、代码块；卡片发不出去时退回纯文本。"""
    for index, chunk in enumerate(split_answer(mask(answer))):
        card = {"schema": "2.0", "config": {"wide_screen_mode": True}, "body": {"elements": [{"tag": "markdown", "content": chunk}]}}
        if not reply(message_id, "interactive", card, f"ans{index}"):
            reply(message_id, "text", {"text": chunk}, f"txt{index}")


def handle(message, question: str) -> None:
    """处理一条白名单用户的消息：回复到它所在的话题，追问时接回同一会话。"""
    topic_key = message.root_id or message.message_id
    message_id = message.message_id
    with session_guard:
        lock = session_locks.setdefault(topic_key, threading.Lock())
    with lock:
        try:
            reply(message_id, "text", {"text": ACK_REPLY}, "ack")
            result = run_traecli(question, sessions.get(topic_key, {}).get("thread_id", ""))
            log.info("Trae answered, thread_id=%s, elapsed=%ss, tools=%s", result["thread_id"], result["elapsed"], result["tools"])
            sessions[topic_key] = {"thread_id": result["thread_id"], "chat_id": message.chat_id, "updated": time.strftime("%Y-%m-%d %H:%M:%S")}
            save_sessions()
            reply_answer(message_id, result["answer"])
        except TraeTimeout:
            reply(message_id, "text", {"text": TIMEOUT_REPLY}, "err")
        except Exception as e:
            log.exception("Handle failed, message_id=%s", message_id)
            reply(message_id, "text", {"text": f"{ERROR_REPLY}\n{mask(str(e))[:300]}"}, "err")


def on_message(data) -> None:
    """im.message.receive_v1：收到发给机器人的消息。处理放后台线程，事件要在 3 秒内返回。"""
    message = data.event.message
    sender = data.event.sender
    open_id = sender.sender_id.open_id
    log.info("Message received, message_id=%s, chat_id=%s, root_id=%s, sender=%s", message.message_id, message.chat_id, message.root_id, open_id)
    if sender.sender_type != "user" or open_id not in ALLOW_OPEN_IDS:
        log.warning("Sender not allowed, skipped, sender=%s", open_id)
        return
    with handled_guard:
        if message.message_id in handled_message_ids:
            return
        handled_message_ids[message.message_id] = True
        while len(handled_message_ids) > 5000:
            handled_message_ids.popitem(last=False)
    if message.message_type != "text":
        executor.submit(reply, message.message_id, "text", {"text": "目前只支持文字消息。"}, "unsup")
        return
    question = json.loads(message.content or "{}").get("text", "").strip()
    if question:
        executor.submit(handle, message, question)


def main() -> None:
    global api_client
    if not os.path.isfile(TRAECLI):
        sys.exit(f"找不到 traecli：{TRAECLI}，可在 .env 里用 TRAECLI_BIN 指定")
    if ARGS.check is not None:
        result = run_traecli(ARGS.check)
        print(f"会话 {result['thread_id']}，耗时 {result['elapsed']}s，工具调用 {result['tools'] or '无'}")
        print(result["answer"])
        return
    import lark_oapi as lark

    if not APP_ID or not APP_SECRET:
        sys.exit(f"{ENV_FILE} 缺少 FEISHU_APP_ID / FEISHU_APP_SECRET")
    if not ALLOW_OPEN_IDS:
        sys.exit(f"{ENV_FILE} 缺少 ALLOW_OPEN_IDS（允许使用的 open_id，逗号分隔）")
    os.makedirs(WORKDIR, exist_ok=True)
    api_client = lark.Client.builder().app_id(APP_ID).app_secret(APP_SECRET).build()
    handler = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(on_message).build()
    ws_client = lark.ws.Client(APP_ID, APP_SECRET, event_handler=handler, log_level=lark.LogLevel.INFO)
    log.info("Starting long connection, app_id=%s, workdir=%s, profile=%s", APP_ID, WORKDIR, TRAE_PROFILE or "none")
    ws_client.start()


if __name__ == "__main__":
    main()
