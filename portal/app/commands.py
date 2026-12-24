"""Commands written with "/" in the message field (decision 344).

Antigravity knows most of these names itself, so its chats get the text as it was typed. Claude Code has no such commands: the name is
replaced by an instruction that Claude reads and the history hides, so the person sees "/plan …" again in their own message.
A name that is neither in TASKS nor a skill (/compact, /usage) goes to the agent untouched.
"""
import re

from fastapi import APIRouter

from . import accounts, skills, users

BOTH, AGY = ("claude", "agy"), ("agy",)
BROWSER = (
    "Do this in a browser, in the one built into the person's Remote Claude app: the laptop-browser tools without `in`. Only when that browser is "
    "not connected or cannot do it, go on in this order: the person's Chrome (in=chrome), the Chrome on this server, computer use; say in a few "
    "words which one and why. Tell what you found with links to the pages."
)
# name: (what the menu says, who has it, what Claude is told, whether Antigravity is told the same instead of its own command)
TASKS = {
    "persistent": ("Work on the task for a set time, for example 2h", BOTH, "", True),
    "goal": ("Work until the goal is completely finished", BOTH,
             "The text is a goal. Work until it is completely finished: split it into steps, do them, compare the result with the goal by real evidence "
             "and fix what is missing. Do not stop for a progress report or a question you can settle yourself. Stop only when the goal is met, or when "
             "going on needs a decision, an access or an approval that only the person can give.", False),
    "plan": ("Plan carefully before doing the task", BOTH,
             "Plan first and change nothing yet. Read what you need, then show the plan: the goal, the steps in order, what each step touches, the risks "
             "and what is still unclear. Start the work only after the person agrees.", False),
    "grill-me": ("Interview me until the plan is clear", BOTH,
                 "Interview the person before any work. Find the decisions that are still open (goal, limits, choices, edge cases) and ask about them in short "
                 "rounds, the most important first, each question with the answer you would recommend. Use a ui-form block when the chat draws them. Go on until "
                 "nothing important is open, then sum up what was agreed and wait for the go-ahead.", False),
    "browser": ("Search or do it in the built-in browser", BOTH, BROWSER, True),
    "schedule": ("Run it later or on a repeating schedule", BOTH,
                 "Set this up as a schedule or a one-time timer. Work out the time in the person's own time zone and ask when it is unclear. Create it with the "
                 "CronCreate tool, then say in one sentence what will run and when, and that it runs only while this chat is awake. If the tool is not "
                 "available, say so and do not pretend that it is set.", False),
    "teamwork": ("Give a large task to a team of agents", BOTH,
                 "The person asks for a team of agents. Split the task into independent parts with clear roles, run them at the same time (an agent team if this "
                 "chat has one, otherwise subagents), check their results against each other, and report in plain words what each of them did.", False),
    "learn": ("Turn what worked or was corrected into rules and skills", BOTH,
              "Look back over this chat: what worked, what the person corrected, what had to be done twice. Propose one to three rules or skills worth keeping, "
              "each with its text and the place where it would live. Save only what the person approves.", False),
    "boost": ("Several agents on one complex task", AGY, "", False),
    "swarm": ("Many agents in parallel, uses a lot of the limit", AGY, "", False),
}
SKILL = "Load the skill `{name}` and follow it for this request."
# A message with files starts with their list, the command comes after it.
_HEAD = r"\A(\s*(?:Attached files \(read them first[^)]*\):[^\n]*\n(?:Read text attachments completely[^\n]*\n)?\s*)?)"
_CALL = re.compile(_HEAD + r"/([a-z0-9][a-z0-9_-]{0,63})(?=\s|\Z)")
_NOTE = re.compile(_HEAD + r'<portal-command name="([a-z0-9_-]{1,64})">.*?</portal-command>', re.S)


def _skills() -> set[str]:
    return {item["name"] for item in skills.catalog()}


def find(text: str):
    """The command a message begins with: (match, name), or None when the portal has nothing to do with it."""
    match = _CALL.match(text or "")
    if match and (match[2] in TASKS or match[2] in _skills()):
        return match, match[2]
    return None


def known(text: str) -> bool:
    return find(text) is not None


def instruction(name: str, rest: str = "") -> str:
    if name == "persistent":
        from . import persistent
        return persistent.brief(persistent.duration(rest)[0] or persistent.USUAL)
    return TASKS[name][2] if name in TASKS else SKILL.format(name=name)


def for_claude(text: str) -> str:
    found = find(text)
    if not found or not instruction(found[1]):
        return text
    match, name = found
    rest = text[match.end():]
    return f'{match[1]}<portal-command name="{name}">The person chose the command /{name}. {instruction(name, rest)}</portal-command>{rest}'


def for_agy(text: str) -> str:
    """What Antigravity is told besides the message. Its own commands work only at the very beginning, before the list of files."""
    found = find(text)
    if not found:
        return ""
    match, name = found
    own = name not in TASKS or not TASKS[name][3]
    if own and not match[1].strip():
        return ""
    return f"The person chose the command /{name}. " + (instruction(name, text[match.end():]) or f"Use your own /{name} command for this request.")


def restore(text: str) -> str:
    """The message as the person wrote it."""
    return _NOTE.sub(lambda m: f"{m[1]}/{m[2]}", text, count=1) if "<portal-command " in text else text


def subject(text: str) -> str:
    """What a message is about, for the name of a chat: the command and the time in front of the task say nothing."""
    from . import persistent
    match = re.match(r"\s*/persistent(?=\s|\Z)", text)
    return (persistent.duration(text[match.end():])[1] or text) if match else text


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/prefs/commands")
    def listing():
        mail = users.email.get()
        hidden = bool(mail) and "skills" in accounts.closed_for(mail)
        return {"tasks": [{"name": name, "about": about, "engines": list(engines)} for name, (about, engines, _, _) in TASKS.items()],
                "skills": [] if hidden else [{"name": item["name"], "about": item["description"]} for item in skills.catalog()]}

    return router
