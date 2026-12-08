#!/usr/bin/env python3
"""Telegram quiz bot for course notes, using a local LLM.

Flow: pick a random note -> the model writes a question and answer -> only the
question is sent to Telegram -> the user's reply is graded by the model.

Usage:
    quizbot.py          run the bot (needs the bot token in ./token)
    quizbot.py test N   N offline question + grading rounds, no Telegram

Telegram commands:
    /quiz         ask a question now
    /next         jump to the next scheduled quiz (to test the timer)
    /set TIME     when the next question comes: 14:30, 2:30pm, 2pm, 14
    /freq LENGTH  gap between questions: 90, 45m, 2h, 1h30m (bare number = minutes)
    /skip         reveal the answer to the current question
    /help         list the commands

Each question schedules the following one: time it was sent + frequency.

After editing this file: systemctl --user restart quizbot
"""
import json
import random
import re
import secrets
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

HERE = Path(__file__).resolve().parent
TOKEN_FILE = HERE / "token"        # Telegram bot token; keep it private
STATE_FILE = HERE / "state.json"   # paired chat, current question, read position

# Notes are laid out as: Level N / course / ... / topic.md
VAULT = Path.home() / "syncthing/Obsidian/Algonquin College"
CURRENT_LEVEL_CHANCE = 0.8         # highest Level; the rest is shared by older ones
MIN_NOTE_BYTES = 1024              # skip near-empty notes
NOTE_CHARS = 6000                  # most text sent to the model (CPU is slow)

LLM_URL = "http://127.0.0.1:9931/v1/chat/completions"
MODEL = "Quizzer"                  # change the real model in ~/presets.ini

QUIZ_HOURS = range(9, 22)          # timed quizzes only from 9:00 to 21:59
DEFAULT_FREQUENCY = 60             # minutes; change it from Telegram with /freq
MIN_FREQUENCY = 1                  # writing a question itself takes 1-2 minutes
MAX_FREQUENCY = 7 * 24 * 60
RETRY_DELAY = timedelta(minutes=10)  # after a failed timed quiz

# Phrasings that only make sense with answer options or with the note open.
# The small model ignores instructions about this, so it is checked in code.
BAD_WORDING = re.compile(
    r"which of the following|the (provided |given )?note|provided text"
    r"|section \d|\(\d+\.\d+\)"
)

MAX_QUESTION_WORDS = 25            # longer questions are hard to follow

HELP = """Commands:
/quiz - ask a question now
/next - jump to the next scheduled question
/set TIME - time of the next question (14:30, 2:30pm, 2pm)
/freq LENGTH - gap between questions (5m, 45m, 2h, 1h30m)
/skip - show the answer to the current question
/help - show this list"""


def log(*parts):
    """Print to the systemd journal without buffering."""
    print(*parts, flush=True)


# ---------------------------------------------------------------------------
# Choosing a note
# ---------------------------------------------------------------------------

def pick_note():
    """Pick a level (favouring the current one), then a course, then a note."""
    # Sort by number, so "Level 10" counts as higher than "Level 9".
    levels = sorted(
        (path for path in VAULT.glob("Level *") if path.is_dir()),
        key=lambda path: int(path.name.split()[-1]),
    )
    current, older = levels[-1], levels[:-1]

    # Retry in case the chosen course has no usable notes.
    for _ in range(30):
        use_current = not older or random.random() < CURRENT_LEVEL_CHANCE
        level = current if use_current else random.choice(older)

        courses = [path for path in level.iterdir() if path.is_dir()]
        if not courses:
            continue

        notes = [
            path for path in random.choice(courses).rglob("*.md")
            if path.stat().st_size > MIN_NOTE_BYTES
        ]
        if notes:
            return random.choice(notes)

    raise RuntimeError("no usable note found")


def excerpt(path):
    """Return the note, or a random slice of it if it is long."""
    text = path.read_text(errors="replace")
    if len(text) <= NOTE_CHARS:
        return text
    start = random.randrange(len(text) - NOTE_CHARS)
    return text[start:start + NOTE_CHARS]


# ---------------------------------------------------------------------------
# Talking to the model
# ---------------------------------------------------------------------------

def ask_model(system_prompt, user_prompt, fields, temperature):
    """Send one request to llama-server and return its JSON reply as a dict.

    `fields` maps each required JSON key to its schema. The server forces the
    model's output to match it.
    """
    schema = {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }
    body = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "seed": random.randrange(2**31),
        "max_tokens": 600,
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "reply", "strict": True, "schema": schema},
        },
    }
    request = urllib.request.Request(
        LLM_URL, json.dumps(body).encode(), {"Content-Type": "application/json"}
    )
    # Long timeout: the model may need loading, and CPU inference is slow.
    with urllib.request.urlopen(request, timeout=900) as response:
        content = json.load(response)["choices"][0]["message"]["content"]

    reply = json.loads(content)
    if any(not str(reply.get(key, "")).strip() for key in fields):
        raise ValueError("model returned an empty field")
    return reply


def is_usable(question, answer):
    """Reject questions that give away the answer, ramble or are badly worded."""
    if len(question.split()) > MAX_QUESTION_WORDS:
        return False
    question = question.lower()
    leaks_answer = answer.strip(" .").lower() in question
    yes_no = re.match(r"(is|are|does|did|can|will|should|was|were)\b", question)
    copied_example = "ping command help you check" in question
    return not (leaks_answer or yes_no or copied_example or BAD_WORDING.search(question))


def make_question(max_notes=3, tries_per_note=2):
    """Return {"topic", "question", "answer"} built from a random note."""
    system_prompt = (
        "You are a friendly study buddy. Using the course note, ask the student "
        "one easy, casual question, the way you would ask a friend out loud. "
        "Use plain everyday words and one short sentence of under 20 words. "
        "Ask about only one thing: a main idea, what something does, or which "
        "command to use. Do not compare several things or ask about tiny details. "
        "The question must make sense without seeing the note and must not "
        "contain its answer. Never ask a yes/no question. "
        "Give a short, correct answer in plain words.\n"
        "Good: What does the ping command help you check?\n"
        "Bad: Which operator is specifically required within one syntax, whereas "
        "another syntax typically requires something else?"
    )
    text_field = {"type": "string"}
    fields = {"question": text_field, "answer": text_field}

    # Some notes only produce bad questions, so move on to another note.
    for _ in range(max_notes):
        path = pick_note()
        topic = str(path.relative_to(VAULT).with_suffix(""))
        user_prompt = f"Topic: {topic}\n\nNote:\n{excerpt(path)}"

        for _ in range(tries_per_note):
            reply = ask_model(system_prompt, user_prompt, fields, temperature=0.8)
            if is_usable(reply["question"], reply["answer"]):
                return {"topic": topic, **reply}

    raise ValueError("no usable question after retries")


def grade(quiz, student_answer):
    """Return {"explanation", "verdict"} for the student's answer."""
    system_prompt = (
        "You grade a student's answer by comparing it with the reference answer. "
        "Accept different wording with the same meaning. An answer that is "
        "off-topic, nonsense or 'I don't know' is incorrect. Judge only what the "
        "student wrote. Explain in one or two sentences, then give the verdict."
    )
    user_prompt = (
        f"Question: {quiz['question']}\n"
        f"Reference answer: {quiz['answer']}\n"
        f"Student's answer: {student_answer}"
    )
    # "explanation" comes first so the model reasons before choosing a verdict.
    fields = {
        "explanation": {"type": "string"},
        "verdict": {"type": "string",
                    "enum": ["Correct", "Partly correct", "Incorrect"]},
    }
    return ask_model(system_prompt, user_prompt, fields, temperature=0.1)


# ---------------------------------------------------------------------------
# Telegram and saved state
# ---------------------------------------------------------------------------

def telegram(method, params, timeout=30):
    """Call a Telegram Bot API method and return its result."""
    token = TOKEN_FILE.read_text().strip()
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        json.dumps(params).encode(),
        {"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)["result"]
    except Exception as error:
        # The URL contains the token, so never let the original error be logged.
        raise RuntimeError(
            f"Telegram {method} failed: {type(error).__name__} "
            f"{getattr(error, 'code', '')}"
        ) from None


def send(state, text):
    """Message the paired chat (Telegram caps messages at 4096 characters)."""
    telegram("sendMessage", {"chat_id": state["chat"], "text": text[:4000]})


def load_state():
    return json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}


def save_state(state):
    """Write via a temporary file so a crash can't leave half a file."""
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state))
    temporary.chmod(0o600)
    temporary.replace(STATE_FILE)


# ---------------------------------------------------------------------------
# Quiz actions
# ---------------------------------------------------------------------------

def ask_quiz(state):
    """Generate a question, send it, and schedule the one after it."""
    quiz = make_question()

    # Don't lose an unanswered question without showing its answer.
    if "quiz" in state:
        send(state, f"Previous question's answer: {state['quiz']['answer']}")
    send(state, f"📝 {quiz['topic']}\n\n{quiz['question']}")

    sent = datetime.now()
    state["quiz"] = quiz
    state["last_sent"] = sent.isoformat()
    set_next(state, after_frequency(state, sent))
    log("asked:", quiz["topic"])


def finish_quiz(state):
    """Forget the current question."""
    state.pop("quiz", None)
    save_state(state)


def next_line(state):
    """Sentence telling the user when the next question is due."""
    moment = next_time(state)
    if moment <= datetime.now():
        return "Next question: shortly."
    return f"Next question: {moment:%a %H:%M} ({moment:%I:%M %p})"


def answer_quiz(state, text):
    send(state, "Checking…")
    quiz = state["quiz"]
    result = grade(quiz, text[:1000])
    send(state, f"{result['verdict']}\n{result['explanation']}\n\n"
                f"Reference answer: {quiz['answer']}\n\n{next_line(state)}")
    finish_quiz(state)
    log("graded:", result["verdict"])


# ---------------------------------------------------------------------------
# Schedule
# ---------------------------------------------------------------------------

def frequency(state):
    return timedelta(minutes=state.get("frequency", DEFAULT_FREQUENCY))


def within_hours(moment):
    """Move a time that falls in the quiet hours to the next morning."""
    if moment.hour in QUIZ_HOURS:
        return moment
    morning = moment.replace(hour=QUIZ_HOURS.start, minute=0, second=0, microsecond=0)
    return morning if moment < morning else morning + timedelta(days=1)


def after_frequency(state, start):
    """The scheduled time that follows `start`."""
    return within_hours(start + frequency(state))


def next_time(state):
    return datetime.fromisoformat(state["next"])


def set_next(state, moment):
    """Save the next quiz time, so it survives a restart."""
    state["next"] = moment.isoformat()
    save_state(state)
    log(f"next quiz: {moment:%a %H:%M}")


def run_timer(state):
    """Ask the scheduled question if its time has come."""
    now = datetime.now()
    if "chat" not in state or now < next_time(state):
        return
    # E.g. the machine was off at the scheduled time and it is now night.
    manual = state.pop("manual", False)
    if now.hour not in QUIZ_HOURS and not manual:
        set_next(state, within_hours(now))
        return
    # Book a retry first; a successful question overwrites it.
    set_next(state, now + RETRY_DELAY)
    ask_quiz(state)


# ---------------------------------------------------------------------------
# Reading command arguments
# ---------------------------------------------------------------------------

def parse_clock(text):
    """Turn "14:30", "2:30pm", "2 PM" or "14" into (hour, minute), else None."""
    match = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(?:([ap])\.?m\.?)?",
                         text.strip().lower())
    if not match:
        return None
    hour, minute, half = int(match[1]), int(match[2] or 0), match[3]
    if half:  # 12-hour clock: 12am is 00:00 and 12pm is 12:00
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if half == "p" else 0)
    return (hour, minute) if hour < 24 and minute < 60 else None


def parse_length(text):
    """Turn "90", "45m", "2h" or "1h30m" into minutes, else None."""
    text = text.replace(" ", "").lower()
    if re.fullmatch(r"\d+", text):
        return int(text)
    match = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?", text)
    if not text or not match:
        return None
    return int(match[1] or 0) * 60 + int(match[2] or 0)


def command_set(state, argument):
    clock = parse_clock(argument)
    if not clock:
        send(state, f"Usage: /set 14:30 or /set 2:30pm. "
                    f"Next quiz: {next_time(state):%a %H:%M}")
        return
    now = datetime.now()
    moment = now.replace(hour=clock[0], minute=clock[1], second=0, microsecond=0)
    if moment <= now:
        moment += timedelta(days=1)  # already passed today
    # A time chosen by hand is honoured even in the quiet hours.
    state["manual"] = True
    set_next(state, moment)
    send(state, f"Next quiz: {moment:%a %H:%M} ({moment:%I:%M %p})")


def command_freq(state, argument):
    minutes = parse_length(argument)
    if minutes is None or not MIN_FREQUENCY <= minutes <= MAX_FREQUENCY:
        send(state, f"Usage: /freq 45m, /freq 2h or /freq 1h30m ({MIN_FREQUENCY} minute "
                    f"to 7 days). Now: every {state.get('frequency', DEFAULT_FREQUENCY)} min.")
        return
    state["frequency"] = minutes
    # Count from the last question; if that is already overdue, ask now.
    now = datetime.now()
    last = state.get("last_sent")
    start = datetime.fromisoformat(last) if last else now
    set_next(state, within_hours(max(now, start + frequency(state))))
    state.pop("manual", None)
    save_state(state)
    send(state, f"Every {minutes} min. Next quiz: {next_time(state):%a %H:%M}")


# ---------------------------------------------------------------------------
# Incoming messages
# ---------------------------------------------------------------------------

def handle_message(state, message, pairing_code):
    """React to one Telegram message."""
    chat = message["chat"]
    text = message.get("text", "").strip()

    # Until paired, accept only "/start <code>" from a private chat.
    if "chat" not in state:
        if chat["type"] == "private" and text == f"/start {pairing_code}":
            state["chat"] = chat["id"]
            save_state(state)
            send(state, f"Paired. {HELP}")
            log("paired")
        return

    # Ignore everyone else, and non-text messages.
    if chat["id"] != state["chat"] or not text:
        return

    command, _, argument = text.partition(" ")

    if command in ("/quiz", "/next"):
        # Both do what the timer does, right now, and reschedule from this question.
        send(state, "Writing a question, this takes a minute or two…")
        state.pop("manual", None)
        ask_quiz(state)
        send(state, f"Next quiz: {next_time(state):%a %H:%M}")

    elif command == "/set":
        command_set(state, argument)

    elif command == "/freq":
        command_freq(state, argument)

    elif text == "/skip" and "quiz" in state:
        send(state, f"Answer: {state['quiz']['answer']}\n\n{next_line(state)}")
        finish_quiz(state)

    elif text.startswith("/"):
        send(state, HELP)

    elif "quiz" in state:
        answer_quiz(state, text)

    else:
        send(state, "No active question. Send /quiz for one.")


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def run():
    """Wait for Telegram messages and scheduled times, forever."""
    state = load_state()
    pairing_code = secrets.token_hex(3)
    if "chat" not in state:
        log(f"NOT PAIRED. Send this to your bot:  /start {pairing_code}")

    # Keep the saved time across restarts.
    if "next" not in state:
        set_next(state, after_frequency(state, datetime.now()))
    log(f"next quiz: {next_time(state):%a %H:%M}")

    while True:
        try:
            # Long poll: Telegram holds the request until a message arrives.
            # Wait no longer than the time left, so quizzes start on time.
            left = (next_time(state) - datetime.now()).total_seconds()
            # Unpaired bots have no timer, so just wait for messages.
            wait = max(0, min(50, int(left))) if "chat" in state else 50
            updates = telegram(
                "getUpdates",
                {"offset": state.get("offset", 0), "timeout": wait},
                timeout=wait + 10,
            )

            for update in updates:
                # Mark as read first, so a failing message isn't retried forever.
                state["offset"] = update["update_id"] + 1
                save_state(state)
                if "message" not in update:
                    continue
                try:
                    handle_message(state, update["message"], pairing_code)
                except Exception as error:
                    log("error:", error)
                    if state.get("chat") == update["message"]["chat"]["id"]:
                        send(state, "Something went wrong, please try again.")

            run_timer(state)

        except Exception as error:
            # Usually a network or model hiccup: wait and carry on.
            log("error:", error)
            time.sleep(30)


def test(rounds):
    """Offline check of question generation and grading."""
    for number in range(1, rounds + 1):
        started = time.time()
        quiz = make_question()
        log(f"\n=== {number}: {quiz['topic']}  ({time.time() - started:.0f}s)")
        log("Q:", quiz["question"])
        log("A:", quiz["answer"])

        for label, reply in (("right", quiz["answer"]), ("nonsense", "purple elephants")):
            started = time.time()
            result = grade(quiz, reply)
            log(f"  {label}: {result['verdict']} ({time.time() - started:.0f}s)"
                f" - {result['explanation']}")


if __name__ == "__main__":
    if sys.argv[1:2] == ["test"]:
        test(int(sys.argv[2]) if len(sys.argv) > 2 else 1)
    else:
        run()
