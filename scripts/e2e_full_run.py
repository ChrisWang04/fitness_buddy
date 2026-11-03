"""Full end-to-end run: one simulated user goes through all 5 sections to a final plan,
then the plan is checked for coverage of everything the user said.

The driver is adaptive: after each turn it reads the current section from the SSE
`section` event and sends that section's answer (or a neutral "nothing more to add"
nudge if it was already answered). It stops when the final plan arrives.

Usage (backend running):
    uv run python scripts/e2e_full_run.py                         # local
    uv run python scripts/e2e_full_run.py https://fitnessbuddy-chris.fly.dev

Writes scripts/out/e2e_plan.md, e2e_transcript.md and e2e_report.json for review.
"""

import json
import os
import re
import sys
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv()
BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8080").rstrip("/")
AGENT = "fitness_buddy"
USER_ID = 9002  # dedicated test user
OUT = Path(__file__).parent / "out"
OUT.mkdir(exist_ok=True)
client = httpx.Client(timeout=httpx.Timeout(300, connect=15))

# ---- Simulated user: one answer per section, every fact is checkable ----------------
ANSWERS = {
    "Goals": "I want to lose about 5 kg of fat and get stronger, and run my first 10k race in "
             "4 months. I'm doing it as a charity run with my sister, so it really matters to me.",
    "Profile": "I'm 28, female, 168 cm and 70 kg. I jog casually once in a while but have never "
               "followed a real program. My left knee hurts when I do deep squats.",
    "Schedule": "I can train 3 days a week for about 45 minutes, plus an optional easy run on "
                "Sundays. I train at home only, no gym. I have adjustable dumbbells up to 20 kg, "
                "resistance bands and a pull-up bar.",
    "Preferences": "I enjoy circuit training and running outdoors. I hate burpees and any jumping "
                   "exercises. I prefer a moderate pace where I finish tired but not wrecked.",
    "Nutrition": "I'm vegetarian: no meat or fish, but I eat eggs. I'm lactose intolerant, so no "
                 "regular milk. I meal-prep on Sundays and I'm happy with a modest calorie deficit.",
}
ORDER = ["Goals", "Profile", "Schedule", "Preferences", "Nutrition"]
NUDGE = "I think that covers it for this part — I don't have anything else to add."
FINISH = "That's everything. Please put my full plan together."

# ---- Coverage rubric: (label, regex). Every fact the user gave should shape the plan --
REQUIRED = [
    ("goal: 10k race", r"10\s?k|10\s?km|10-kilometre|10-kilometer"),
    ("goal: ~4 month timeline", r"4[- ]month|four[- ]month|16[- ]week|sixteen[- ]week|month 4|weeks? 1[3-6]"),
    ("goal: fat loss", r"fat loss|lose (about )?5|lose fat|body fat|5 ?kg"),
    ("goal: strength", r"strength|stronger"),
    ("goal: charity run / sister", r"charity|sister"),
    ("profile: age 28", r"\b28\b"),
    ("profile: 168 cm", r"168"),
    ("profile: 70 kg", r"\b70\s?kg|\b70 kilo"),
    ("profile: beginner/new to programs", r"beginner|new to|first (structured )?program|never followed|casual jog|no (prior )?structured|no prior"),
    ("profile: left knee caution", r"knee"),
    ("schedule: 3 days/week", r"3 days|three days|3 ?x|3 sessions|three sessions|3 strength|three weekly"),
    ("schedule: ~45 min", r"45"),
    ("schedule: optional Sunday run", r"sunday"),
    ("schedule: home training", r"\bhome\b"),
    ("equipment: dumbbells", r"dumbbell"),
    ("equipment: resistance bands", r"band"),
    ("equipment: pull-up bar", r"pull-?up|chin-?up"),
    ("prefs: circuits", r"circuit"),
    ("prefs: outdoor running", r"run"),
    ("prefs: no burpees/jumping", r"burpee|jump|low-impact|no-impact"),
    ("prefs: moderate intensity", r"moderate|rpe|not wrecked|conversational"),
    ("nutrition: vegetarian", r"vegetarian"),
    ("nutrition: eggs", r"\beggs?\b"),
    ("nutrition: lactose intolerant", r"lactose"),
    ("nutrition: Sunday meal prep", r"meal[- ]?prep|batch"),
    ("nutrition: modest deficit", r"deficit"),
]
# Things that would CONTRADICT what the user said. A hit is flagged for manual review
# (the plan may mention them only to say "avoid X"), so these are warnings, not failures.
CONTRADICTIONS = [
    ("meat/fish recommended to a vegetarian", r"\b(chicken|beef|pork|turkey|salmon|tuna|fish|shrimp)\b"),
    ("regular milk/whey for lactose intolerance", r"\b(cow'?s milk|whole milk|regular milk|whey concentrate)\b"),
    ("gym-only equipment for a home trainee", r"\b(barbell|cable machine|leg press|smith machine|lat pulldown machine)\b"),
    ("burpees/jumping prescribed", r"\b(box jumps?|jump squats?|jumping jacks|tuck jumps?|burpees?)\b"),
]


def stream_turn(message: str, thread_id: str | None) -> dict:
    ev = {"tokens": [], "thread_id": thread_id, "section": None, "plan_chunks": [], "plan": None,
          "errors": [], "ai_messages": 0}
    body = {"message": message, "user_id": USER_ID, "stream_tokens": True}
    if thread_id:
        body["thread_id"] = thread_id
    t0 = time.time()
    with client.stream("POST", f"{BASE}/{AGENT}/stream", json=body) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            d = json.loads(line[6:])
            t = d.get("type")
            if t == "token":
                ev["tokens"].append(d["content"])
            elif t == "metadata":
                ev["thread_id"] = d["content"].get("thread_id")
            elif t == "section":
                ev["section"] = d["content"]
            elif t == "final_plan_chunk":
                ev["plan_chunks"].append(d["content"])
            elif t == "final_plan":
                ev["plan"] = (d.get("content") or {}).get("markdown")
            elif t == "message" and (d.get("content") or {}).get("type") == "ai":
                ev["ai_messages"] += 1
            elif t == "error":
                ev["errors"].append(d.get("content"))
    ev["secs"] = round(time.time() - t0, 1)
    return ev


transcript, thread, current, answered, plan = [], None, "Goals", set(), None
ai_total, turn_log = 0, []
print(f"Target: {BASE}\n")

for turn in range(1, 21):
    if current in ANSWERS and current not in answered:
        msg = ANSWERS[current]
        answered.add(current)
    elif len(answered) == len(ORDER):
        msg = FINISH
    else:
        msg = NUDGE
    ev = stream_turn(msg, thread)
    thread = ev["thread_id"]
    reply = "".join(ev["tokens"]).strip()
    ai_total += ev["ai_messages"]
    sec = (ev["section"] or {}).get("name") or current
    status = (ev["section"] or {}).get("status")
    turn_log.append({"turn": turn, "sent_for": current, "now_in": sec, "status": status,
                     "secs": ev["secs"], "ai_messages": ev["ai_messages"], "errors": ev["errors"]})
    transcript += [f"**User** ({current}): {msg}", f"**FitnessBuddy** → now in *{sec}*: {reply or '(no text)'}"]
    print(f"turn {turn:2d} | sent {current:<11} | now {sec:<11} {status or '':<11} | "
          f"{ev['secs']:5.1f}s | ai_msgs={ev['ai_messages']} {'| ERR ' + str(ev['errors']) if ev['errors'] else ''}")
    plan = ev["plan"] or ("".join(ev["plan_chunks"]) or None)
    if plan:
        break
    current = sec

# Fallback: the plan may persist without arriving on the stream.
if not plan and thread:
    for _ in range(10):
        r = client.get(f"{BASE}/business_plan/{AGENT}", params={"user_id": USER_ID, "thread_id": thread})
        if r.status_code == 200:
            data = r.json()
            plan = (data.get("markdown_content") or data.get("content")
                    or (data.get("data") or {}).get("markdown_content") or (data.get("data") or {}).get("content"))
            if plan:
                break
        time.sleep(6)

(OUT / "e2e_transcript.md").write_text("\n\n".join(transcript))
checks, warnings = [], []


def check(name, ok, detail=""):
    checks.append((name, ok, detail))


check("final plan produced", bool(plan), f"{len(plan or '')} chars")
check("all 5 section answers were asked for", answered == set(ORDER), f"answered={sorted(answered)}")
if plan:
    (OUT / "e2e_plan.md").write_text(plan)
    low = plan.lower()
    check("plan has headings", len(re.findall(r"^#{1,3} ", plan, re.M)) >= 4)
    check("plan has GFM tables", bool(re.search(r"^\s*\|.*\|\s*\n\s*\|\s*:?-{3,}", plan, re.M)))
    # A cut-off generation ends mid-word on a letter; a finished one ends on punctuation,
    # markdown, a table pipe or an emoji.
    check("plan ends cleanly (not truncated)", not plan.rstrip()[-1:].isalpha())
    for label, rx in REQUIRED:
        check(f"covers {label}", bool(re.search(rx, low, re.I)))
    for label, rx in CONTRADICTIONS:
        hits = sorted({m.group(0) for m in re.finditer(rx, low, re.I)})
        if hits:
            warnings.append(f"{label}: mentions {hits} — review context")

# Persistence: every section summary should exist and carry the user's facts.
url, key = os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SERVICE_ROLE_KEY")
if url and key and thread:
    from supabase import create_client

    sb = create_client(url, key)
    rows = {r["section_id"]: r for r in sb.table("section_states")
            .select("section_id,status,plain_text,agent_id").eq("thread_id", thread).execute().data}
    for s in [x.lower() for x in ORDER]:
        r = rows.get(s)
        check(f"section_states[{s}] saved + done", bool(r) and r["status"] == "done",
              f"status={r['status'] if r else None}")
    summaries = {s: (rows.get(s) or {}).get("plain_text") or "" for s in rows}
    (OUT / "e2e_section_summaries.json").write_text(json.dumps(summaries, indent=2))
    bp = sb.table("business_plans").select("agent_id").eq("thread_id", thread).execute().data
    check("business_plans row saved under fitness_buddy", bool(bp) and bp[0]["agent_id"] == AGENT)

human_turns = len(turn_log)
# Count assistant messages from the persisted thread (SSE `message` events don't reliably
# carry every AI message, so the stream counter undercounts).
hist = client.post(f"{BASE}/history", json={"thread_id": thread}).json().get("messages", []) if thread else []
ai_total = sum(1 for m in hist if m.get("type") == "ai")
human_turns = sum(1 for m in hist if m.get("type") == "human") or human_turns
check("one assistant reply per user turn (no double replies)", ai_total <= human_turns,
      f"{ai_total} AI messages for {human_turns} user turns")
report = {"thread_id": thread, "turns": turn_log, "ai_messages_streamed": ai_total, "human_turns": human_turns,
          "checks": [{"name": n, "ok": o, "detail": d} for n, o, d in checks], "warnings": warnings}
(OUT / "e2e_report.json").write_text(json.dumps(report, indent=2))

print("\n=== checks ===")
for n, o, d in checks:
    print(f"{'PASS' if o else 'FAIL'}  {n}  {d}")
print("\n=== warnings (review in e2e_plan.md) ===")
print("\n".join(warnings) or "none")
print(f"\nAI messages streamed: {ai_total} over {human_turns} user turns "
      f"({'extra replies = double-reply bug' if ai_total > human_turns else 'one reply per turn'})")
passed = sum(o for _, o, _ in checks)
print(f"\n{passed}/{len(checks)} checks passed · thread_id={thread} · files in scripts/out/")
sys.exit(0 if passed == len(checks) else 1)
