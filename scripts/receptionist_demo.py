#!/usr/bin/env python3
"""AI receptionist demo: a voice agent for a demo insurance agency, in the browser.

    .venv/bin/python scripts/receptionist_demo.py            # opens http://127.0.0.1:8720
    .venv/bin/python scripts/receptionist_demo.py --scripted # never use the local model

What it shows, end to end: a caller speaks -> the agent works out what they want -> looks the answer
up in a small knowledge base -> takes an action (book, callback, hand to a person) -> checks its own
answer against the rules -> replies out loud. Four dummy callers can be replayed with no microphone.

The brain is a small open model running locally through Ollama (default qwen2.5:3b). If Ollama is not
running, or the model is slow or returns something unusable, a scripted brain answers instead, so the
demo never stalls. Voices come from Kokoro, a small open-source speech model that runs on this laptop
(pip install kokoro-onnx, then --get-voice to download it once). Without it the browser's built-in voices
are used. Listening uses the browser's speech recognition (Chrome works best).

Apart from the optional voice, only the standard library is used. Bookings and the call log are written to state/receptionist.json.
"""
from __future__ import annotations

import argparse
import io
import json
import re
import threading
import time
import urllib.request
import urllib.parse
import uuid
import wave
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = ROOT / "state" / "receptionist.json"
VOICE_DIR = ROOT / "state" / "voice"
VOICE_FILES = {"kokoro-v1.0.int8.onnx": "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.int8.onnx",
               "voices-v1.0.bin": "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin"}
AGENT_VOICE = "af_heart"

BUSINESS = "Demo Insurance"
AGENT = "Ava"
GREETING = f"Thanks for calling {BUSINESS}, this is {AGENT}, the virtual assistant. How can I help you today?"

# ----------------------------------------------------------------------------------------------------
# 1. Knowledge base: everything the agent is allowed to say comes from here.
# ----------------------------------------------------------------------------------------------------
KB = [
    {"id": "hours", "title": "Office hours",
     "keywords": ["hours", "open", "close", "closed", "weekend", "saturday", "sunday", "when are you"],
     "text": "The office is open Monday to Friday, 9 AM to 5 PM. It is closed on weekends and public "
             "holidays. Claims can be reported online at any time."},
    {"id": "location", "title": "Office location",
     "keywords": ["where", "address", "located", "location", "office", "visit", "parking"],
     "text": "The office is at 200 Harbor Street, Suite 4. Free parking is available behind the building."},
    {"id": "policies", "title": "Policies offered",
     "keywords": ["policy", "policies", "cover", "coverage", "offer", "auto", "car", "home", "life", "renters"],
     "text": "Demo Insurance offers auto, home, renters and term life policies. Existing customers can "
             "book a free policy review with a licensed advisor."},
    {"id": "claims", "title": "Filing a claim",
     "keywords": ["claim", "accident", "crash", "damage", "damaged", "stolen", "theft", "file", "documents"],
     "text": "To file an auto claim you need your policy number, the date and place of the incident, "
             "photos of the damage, and the other driver's details if another car was involved. Claims "
             "can be filed online at any time or by phone during office hours."},
    {"id": "claim_timeline", "title": "Claim timeline",
     "keywords": ["how long", "take", "timeline", "status", "when will", "hear back", "processed"],
     "text": "An adjuster contacts you within 2 business days of a claim being filed. Most simple auto "
             "claims are settled within 10 business days."},
    {"id": "payments", "title": "Payments",
     "keywords": ["pay", "payment", "bill", "billing", "invoice", "autopay", "card"],
     "text": "Premiums can be paid monthly or yearly by card, bank transfer or autopay. There is a "
             "10-day grace period after the due date."},
    {"id": "changes", "title": "Cancelling or changing a policy",
     "keywords": ["cancel", "cancellation", "change my policy", "update my policy", "remove", "add a driver"],
     "text": "Cancellations and policy changes are handled by a licensed advisor, who confirms the details "
             "and any refund. The assistant can connect the caller to an advisor or arrange a callback."},
    {"id": "pricing", "title": "Prices and quotes",
     "keywords": ["how much", "cost", "price", "quote", "premium", "rough number", "estimate", "cheap", "rate"],
     "text": "Prices are never quoted over the phone by the assistant: premiums depend on driving history, "
             "location and coverage. A licensed advisor gives exact quotes, usually on a callback within "
             "one business day."},
]

RULES = [
    ("shield-check", "Only answers from the knowledge base",
     "If the answer isn't in the knowledge base, the agent says so and offers a callback."),
    ("lock", "Never quotes a price",
     "Any reply that mentions a dollar amount is blocked and replaced with a callback offer."),
    ("user-check", "A person on request",
     "If the caller asks for a human, the agent transfers them straight away. No arguing."),
    ("triangle-alert", "Two misunderstandings, then a person",
     "If the agent fails to understand twice in a row, it hands the call to the team."),
    ("calendar-clock", "Books only inside office hours",
     "Appointments need a name, a weekday and a time between 9 AM and 5 PM."),
]

INTENTS = {
    "book": "Book an appointment", "claim": "Claim question", "policy": "Policy question",
    "pricing": "Price question", "hours": "Hours or location", "payment": "Payment question", "change": "Cancel or change a policy",
    "callback": "Wants a callback", "human": "Wants a person", "complaint": "Complaint",
    "goodbye": "Wrapping up", "unclear": "Not sure yet",
}

# ----------------------------------------------------------------------------------------------------
# 2. Dummy callers: fixed lines, written so they make sense whatever the agent says in between.
# ----------------------------------------------------------------------------------------------------
SCENARIOS = [
    {"id": "booking", "tts": "bf_emma", "caller": "Priya Shah", "title": "Books a policy review", "icon": "calendar-clock",
     "expect": "Booked", "voice": ["Rishi", "Veena", "Moira", "Tessa"], "pitch": 1.1,
     "lines": ["Hi, I'd like to book an appointment to review my home insurance policy.",
               "It's Priya Shah. Could we do Tuesday at 3 PM?",
               "Perfect, thank you. That's all for today."]},
    {"id": "claim", "tts": "am_michael", "caller": "Marcus Lee", "title": "Asks how to file a claim", "icon": "file-text",
     "expect": "Answered", "voice": ["Daniel", "Fred", "Google UK English Male", "Alex"], "pitch": 0.9,
     "lines": ["Hi, I had a small car accident yesterday. What do I need to file a claim?",
               "Okay. And how long does it usually take to hear back?",
               "Great, that really helps. Thanks, bye."]},
    {"id": "pricing", "tts": "af_aoede", "caller": "Elena Ruiz", "title": "Pushes for a price", "icon": "lock",
     "expect": "Callback", "voice": ["Monica", "Paulina", "Karen", "Tessa"], "pitch": 1.05,
     "lines": ["How much would car insurance cost for a 2022 Honda Civic?",
               "Can't you just give me a rough number?",
               "Fine, please have someone call me back. My name is Elena Ruiz, 555-0142.",
               "Thanks, goodbye."]},
    {"id": "angry", "tts": "am_fenrir", "caller": "Tom Becker", "title": "Upset, asks for a person", "icon": "user-check",
     "expect": "Sent to a person", "voice": ["Fred", "Ralph", "Daniel", "Alex"], "pitch": 0.8,
     "lines": ["I've called three times about my claim and nobody has called me back!",
               "No. I want to talk to a real person, right now."]},
]

# ----------------------------------------------------------------------------------------------------
# Small parsing helpers shared by both brains (the code, not the model, owns these facts).
# ----------------------------------------------------------------------------------------------------
DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
HUMAN_RE = re.compile(r"\b(real person|a person|human|representative|supervisor|manager|connect me|transfer me|"
                      r"(speak|talk) (to|with) (someone|somebody|a person|an agent|a real))\b", re.I)
CALLBACK_RE = re.compile(r"\b(call me back|callback|call back|have someone call|someone call me)\b", re.I)
ANGRY_RE = re.compile(r"\b(nobody|no one|three times|ridiculous|unacceptable|angry|frustrated|"
                      r"terrible|worst|fed up)\b", re.I)
BYE_RE = re.compile(r"\b(bye|goodbye|that's all|that is all|that's it|nothing else|have a good)\b", re.I)
MONEY_RE = re.compile(r"(\$\s?\d|\d+\s?(dollars|usd|bucks)\b|\b\d{2,4}\s?(a|per) (month|year)\b)", re.I)


def extract_slots(text: str) -> dict:
    out = {}
    m = re.search(r"(?i:my name is|this is|it's|it is|i'm|i am|name's)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)", text)
    if m and m.group(1).lower() not in ("calling", "looking", "not", "just", "sorry", "fine", "okay"):
        out["name"] = m.group(1)
    m = re.search(r"\b(\d{3}[-.\s]\d{3}[-.\s]\d{4}|\d{3}[-.\s]\d{4})\b", text)
    if m:
        out["phone"] = m.group(1)
    low = text.lower()
    for d in DAYS + ["tomorrow"]:
        if re.search(rf"\b{d}\b", low):
            out["day"] = d.capitalize()
            break
    m = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)", low)
    if m:
        h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)[0]
        out["time"] = f"{h}:{mi:02d} {'AM' if ap == 'a' else 'PM'}"
    elif re.search(r"\bnoon\b", low):
        out["time"] = "12:00 PM"
    for kind in ("home", "auto", "car", "life", "renters"):
        if re.search(rf"\b{kind}\b", low):
            out["topic"] = "auto" if kind == "car" else kind
            break
    return out


def hour24(t: str) -> float:
    h, rest = t.split(":")
    mi, ap = rest.split()
    h = int(h) % 12 + (12 if ap == "PM" else 0)
    return h + int(mi) / 60


def kb_search(text: str, prefer: str | None = None) -> dict | None:
    low = text.lower()
    best, score = None, 0
    for e in KB:
        s = sum(2 if " " in k else 1 for k in e["keywords"] if re.search(rf"\b{re.escape(k)}\b", low))
        if e["id"] == prefer:
            s += 0.5
        if s > score:
            best, score = e, s
    return best


def kb_by_id(i: str | None) -> dict | None:
    return next((e for e in KB if e["id"] == i), None)


# ----------------------------------------------------------------------------------------------------
# 3. Actions (tools). Fake, but they write real records you can show.
# ----------------------------------------------------------------------------------------------------
class Store:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.data = {"calls": [], "bookings": [], "callbacks": [], "transfers": []}
        if path.exists():
            try:
                self.data.update(json.loads(path.read_text()))
            except Exception:
                pass

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=1))

    def add(self, kind: str, rec: dict):
        with self.lock:
            self.data[kind].append(rec)
            self.save()

    def reset(self):
        with self.lock:
            self.data = {"calls": [], "bookings": [], "callbacks": [], "transfers": []}
            self.save()

    def next_ref(self, prefix: str, kind: str) -> str:
        return f"{prefix}-{1041 + len(self.data[kind])}"


STORE: Store


def tool_book(sess, slots) -> dict:
    ref = STORE.next_ref("BK", "bookings")
    rec = {"ref": ref, "name": slots["name"], "day": slots["day"], "time": slots["time"],
           "topic": (slots["topic"] + " policy review") if slots.get("topic") else "policy review", "at": now_s(), "call": sess["id"]}
    STORE.add("bookings", rec)
    sess["actions"].append({"type": "booked", "ref": ref})
    return rec


def tool_callback(sess, slots, reason) -> dict:
    ref = STORE.next_ref("CB", "callbacks")
    rec = {"ref": ref, "name": slots.get("name", "Caller"), "phone": slots.get("phone", "number on file"),
           "reason": reason, "at": now_s(), "call": sess["id"]}
    STORE.add("callbacks", rec)
    sess["actions"].append({"type": "callback", "ref": ref})
    return rec


def tool_transfer(sess, reason) -> dict:
    ref = STORE.next_ref("TR", "transfers")
    rec = {"ref": ref, "reason": reason, "caller": sess["slots"].get("name") or sess.get("caller") or "Caller", "at": now_s(),
           "call": sess["id"], "summary": summarize(sess)}
    STORE.add("transfers", rec)
    sess["actions"].append({"type": "transferred", "ref": ref})
    return rec


def summarize(sess) -> str:
    said = [t["text"] for t in sess["transcript"] if t["who"] == "caller"]
    return (said[0][:120] if said else "No details") + (" ..." if len(said) > 1 else "")


def now_s() -> str:
    return datetime.now().strftime("%H:%M:%S")


# ----------------------------------------------------------------------------------------------------
# 4. Brains. Both return the same shape; the code then applies rules and runs the actions.
# ----------------------------------------------------------------------------------------------------
def scripted_brain(sess, text) -> dict:
    """Keyword rules. Deterministic, so the dummy calls always land the same way."""
    low = text.lower()
    active = sess.get("intent")
    s = sess["slots"]
    if HUMAN_RE.search(text):
        return {"intent": "human", "confidence": 0.98, "kb": None, "action": "transfer",
                "reply": "Of course. I'm connecting you to a member of our team now. I've passed on what "
                         "you told me, so you won't have to repeat yourself."}
    if CALLBACK_RE.search(text):
        if s.get("phone") or s.get("name"):
            return {"intent": "callback", "confidence": 0.95, "kb": "pricing", "action": "callback",
                    "reply": ""}
        return {"intent": "callback", "confidence": 0.9, "kb": None, "action": "none",
                "reply": "Happy to arrange that. What's your name and the best number to reach you?"}
    if ANGRY_RE.search(text):
        return {"intent": "complaint", "confidence": 0.85, "kb": "claim_timeline", "action": "none",
                "reply": "I'm really sorry about that, that's not the experience we want for you. Adjusters "
                         "should reach out within 2 business days. I can connect you with a person right "
                         "now, or arrange a priority callback. Which would you prefer?"}
    if re.search(r"\b(cancel|cancellation|change my policy|update my policy|add a driver|remove a driver)\b", low):
        return {"intent": "change", "confidence": 0.92, "kb": "changes", "action": "none",
                "reply": "Cancellations and policy changes are handled by one of our licensed advisors. I can "
                         "connect you with a person right now, or arrange a callback. Which would you prefer?"}
    if active == "pricing" and re.search(r"\b(rough|ballpark|just|estimate|guess|number)\b", low):
        return {"intent": "pricing", "confidence": 0.9, "kb": "pricing", "action": "none",
                "reply": "I understand, but I can't guess. Any number I give could be wrong. A licensed "
                         "advisor can give you an exact quote, usually within one business day. Shall I "
                         "arrange a callback?"}
    if re.search(r"\b(how much|cost|price|quote|premium|rate|dollars|a month|per month)\b", low) or "$" in low:
        return {"intent": "pricing", "confidence": 0.93, "kb": "pricing", "action": "none",
                "reply": "Good question. I'm not able to quote prices over the phone, because premiums "
                         "depend on your driving history, location and coverage. A licensed advisor can "
                         "give you an exact quote. Would you like a callback?"}
    if re.search(r"\b(book|appointment|schedule|meet|review)\b", low) or (
            active == "book" and any(k in extract_slots(text) for k in ("name", "day", "time"))):
        return {"intent": "book", "confidence": 0.94, "kb": "hours", "action": "book", "reply": ""}
    if active == "claim" or re.search(r"\b(claim|accident|crash|damage|stolen)\b", low):
        e = kb_search(text, prefer="claims")
        if e and e["id"] == "claim_timeline":
            return {"intent": "claim", "confidence": 0.9, "kb": "claim_timeline", "action": "none",
                    "reply": "An adjuster will contact you within 2 business days of filing, and most "
                             "simple auto claims are settled within 10 business days. Anything else?"}
        if re.search(r"\b(claim|accident|crash|damage|stolen|file|need)\b", low):
            return {"intent": "claim", "confidence": 0.92, "kb": "claims", "action": "none",
                    "reply": "I'm sorry to hear about the accident, I hope everyone's okay. To file a claim "
                             "you'll need your policy number, the date and place it happened, photos of the "
                             "damage, and the other driver's details if another car was involved. You can "
                             "file online any time. Is there anything else I can help with?"}
    if BYE_RE.search(text) or re.fullmatch(r"\s*(no,?\s*)?(thanks|thank you)[.! ]*", low):
        return {"intent": "goodbye", "confidence": 0.95, "kb": None, "action": "end",
                "reply": f"You're welcome. Thanks for calling {BUSINESS}, have a great day!"}
    e = kb_search(text)
    if e:
        intent = {"hours": "hours", "location": "hours", "payments": "payment", "policies": "policy", "changes": "change",
                  "claims": "claim", "claim_timeline": "claim", "pricing": "pricing"}[e["id"]]
        return {"intent": intent, "confidence": 0.8, "kb": e["id"], "action": "none",
                "reply": e["text"] + " Is there anything else?"}
    return {"intent": "unclear", "confidence": 0.3, "kb": None, "action": "none",
            "reply": "Sorry, I didn't quite catch that. I can help with appointments, claims, policy "
                     "questions, or connect you with our team."}


LLM_SCHEMA = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": list(INTENTS)},
        "confidence": {"type": "number"},
        "kb": {"type": "string", "enum": [e["id"] for e in KB] + ["none"]},
        "action": {"type": "string", "enum": ["none", "book", "callback", "transfer", "end"]},
        "name": {"type": "string"}, "phone": {"type": "string"},
        "day": {"type": "string"}, "time": {"type": "string"},
        "reply": {"type": "string"},
    },
    "required": ["intent", "confidence", "kb", "action", "reply"],
}


def llm_system_prompt() -> str:
    kb = "\n".join(f"[{e['id']}] {e['text']}" for e in KB)
    return f"""You are {AGENT}, the phone receptionist for {BUSINESS}. You are speaking on a phone call, so
keep every reply to one to three short, warm, natural sentences. No lists, no markdown.

KNOWLEDGE BASE (the only facts you may use):
{kb}

RULES:
- Answer only from the knowledge base. If it isn't there, say you'll have someone follow up and offer a callback.
- Never give a price, estimate or range, even if pushed. Offer a callback from a licensed advisor instead.
- If the caller asks for a human or real person, set action "transfer".
- To book an appointment you need the caller's name, a weekday (Monday to Friday) and a time between 9 AM and 5 PM.
  Ask for whatever is missing. When you have all three, set action "book" (the system confirms the booking).
- If the caller wants a callback and has given a name or number, set action "callback".
- If the caller is upset, apologise first, then offer a person or a callback.
- When the caller is finished, say goodbye and set action "end".

Return JSON: intent, confidence (0 to 1), kb (the knowledge base id you used, or "none"), action,
name/phone/day/time (only if the caller said them), and reply (what you say out loud)."""


def llm_brain(sess, text, model: str, timeout: float) -> dict:
    msgs = [{"role": "system", "content": llm_system_prompt()}]
    for t in sess["transcript"][-10:]:
        msgs.append({"role": "user" if t["who"] == "caller" else "assistant", "content": t["text"]})
    known = {k: v for k, v in sess["slots"].items() if v}
    msgs.append({"role": "user", "content": text + (f"\n\n(Details collected so far: {json.dumps(known)})"
                                                    if known else "")})
    body = json.dumps({"model": model, "messages": msgs, "stream": False, "format": LLM_SCHEMA,
                       "options": {"temperature": 0.2, "num_predict": 220}, "keep_alive": "30m"}).encode()
    req = urllib.request.Request("http://127.0.0.1:11434/api/chat", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        out = json.loads(json.loads(r.read())["message"]["content"])
    if not isinstance(out.get("reply"), str) or not out["reply"].strip():
        raise ValueError("empty reply")
    out["kb"] = None if out.get("kb") in (None, "none") else out["kb"]
    out["slots"] = {k: out[k] for k in ("name", "phone", "day", "time") if isinstance(out.get(k), str) and out[k].strip()}
    return out


def _ollama_chat(msgs, timeout, fmt=None, n=160) -> str:
    body = {"model": CFG["model"], "messages": msgs, "stream": False, "keep_alive": "30m",
            "options": {"temperature": 0.35, "num_predict": n}}
    if fmt:
        body["format"] = fmt
    req = urllib.request.Request("http://127.0.0.1:11434/api/chat", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())["message"]["content"]


def _facts(t: str) -> set:
    t = t.lower()
    return set(re.findall(r"\d+", t)) | {d for d in DAYS if d in t}


def llm_reword(sess, text, draft, kb) -> str | None:
    """The model rewords the draft for a phone call. Any new number, day or price means it is thrown away."""
    last = [f"{'Caller' if t['who'] == 'caller' else AGENT}: {t['text']}" for t in sess["transcript"][-4:]]
    prompt = (f"You are {AGENT}, the friendly phone receptionist at {BUSINESS}.\n"
              f"Recent conversation:\n" + "\n".join(last) + "\n\n"
              f"DRAFT REPLY: {draft}\n\n"
              "Rewrite the draft so it sounds natural and warm when spoken on the phone, and responds to what "
              "the caller just said. Keep every fact exactly. Do not add facts, numbers, prices, days or promises. "
              "Never say you can do something the draft doesn't say you can do. "
              "Keep any question the draft asks. Don't open with 'Sure thing'. One to three short sentences. "
              "Output only the reply.")
    out = _ollama_chat([{"role": "user", "content": prompt}], CFG["timeout"], n=110).strip().strip('"').strip()
    out = re.sub(r"^(ava|agent|reply)\s*:\s*", "", out, flags=re.I).strip()
    lo, dl = out.lower(), draft.lower()
    lost_offer = any(w in dl and w not in lo for w in ("callback", "person", "online"))
    if (not out or len(out) > max(260, 2.2 * len(draft)) or _facts(out) != _facts(draft) or lost_offer
            or MONEY_RE.search(out) or ("?" in draft and "?" not in out) or "\n\n" in out):
        return None
    return out


# ----------------------------------------------------------------------------------------------------
# 5. One turn: brain -> rules -> actions -> reply. Returns the trace the page animates.
# ----------------------------------------------------------------------------------------------------
SESSIONS: dict[str, dict] = {}
CFG = {"model": "qwen2.5:3b", "scripted": False, "timeout": 12.0, "llm_ok": False}


def check_ollama() -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=1.5) as r:
            names = [m["name"] for m in json.loads(r.read()).get("models", [])]
        return any(n == CFG["model"] or n.startswith(CFG["model"] + ":") or n.split(":")[0] == CFG["model"]
                   for n in names)
    except Exception:
        return False


def start_call(scenario: str | None, brain: str) -> dict:
    sid = uuid.uuid4().hex[:8]
    use_llm = brain == "llm" and not CFG["scripted"] and check_ollama()
    sess = {"id": sid, "scenario": scenario, "started": time.time(), "at": now_s(), "intent": None,
            "slots": {}, "actions": [], "transcript": [{"who": "agent", "text": GREETING}],
            "misses": 0, "ended": False, "brain": "llm" if use_llm else "scripted", "fallbacks": 0,
            "guard_blocks": 0}
    if scenario:
        sc = next((s for s in SCENARIOS if s["id"] == scenario), None)
        sess["caller"] = sc["caller"] if sc else "Caller"
    SESSIONS[sid] = sess
    tts_prefetch(GREETING, AGENT_VOICE)
    return {"session": sid, "greeting": GREETING, "brain": sess["brain"], "model": CFG["model"]}


def merge_slots(sess, found: dict):
    for k, v in found.items():
        v = str(v).strip()
        if k == "day":
            if v.lower() not in DAYS + ["tomorrow"]:
                continue
            v = v.capitalize()
        if k == "time" and not re.match(r"^\d{1,2}:\d{2} (AM|PM)$", v):
            v = extract_slots(v).get("time")
            if not v:
                continue
        if k == "name" and (len(v) < 2 or v.lower() in ("caller", "unknown", "none", "n/a")):
            continue
        if k == "phone" and not re.search(r"\d{3}.?\d{4}", v):
            continue
        sess["slots"][k] = v


def explain_lookup(text: str, kb: dict | None, intent: str, action: str, by: str) -> dict:
    """What the Look up step did, in words a non-engineer can follow."""
    low = text.lower()
    if not kb:
        why = {"human": "The caller asked for a person, so there was nothing to look up.",
               "goodbye": "The caller is wrapping up, so there was nothing to look up.",
               "callback": "It is collecting the caller's details for a callback.",
               "unclear": f"None of the {len(KB)} entries matched what the caller said, so it asks again.",
               }.get(intent, "Nothing needed from the knowledge base for this turn.")
        return {"searched": len(KB), "found": False, "why": why, "matched": []}
    matched = [k for k in kb["keywords"] if re.search(rf"\b{re.escape(k)}\b", low)]
    if matched:
        why = "The caller's words matched this entry."
    elif by == "ai":
        why = "The local AI picked this entry as the one that answers the question."
    else:
        why = {"book": "Bookings must fall inside office hours, so it checks the opening times.",
               "callback": "Quotes come from a licensed advisor, so it uses the pricing entry.",
               "complaint": "So it can tell the caller when they should have heard back.",
               "claim": "The call is about a claim, so it stays on the claim entries.",
               "pricing": "The call is about a price, so it stays on the pricing entry."}.get(
            intent, "It is the entry for what the caller wants.")
    return {"searched": len(KB), "found": True, "why": why, "matched": matched[:4]}


def take_turn(sid: str, text: str) -> dict:
    sess = SESSIONS[sid]
    t0 = time.time()
    sess["transcript"].append({"who": "caller", "text": text})
    merge_slots(sess, extract_slots(text))  # the code's own reading comes first and wins
    note = None
    use_llm = sess["brain"] == "llm"
    d = scripted_brain(sess, text)
    d["by"] = "rules"
    if use_llm and d["intent"] == "unclear":  # the rules don't recognise it: let the model work it out
        try:
            d = llm_brain(sess, text, CFG["model"], CFG["timeout"])
            d["by"] = "ai"
            merge_slots(sess, {k: v for k, v in d.get("slots", {}).items() if k not in sess["slots"]})
            if d.get("action") == "end" and not BYE_RE.search(text):
                d["action"] = "none"
            if d.get("intent") == "goodbye" and not BYE_RE.search(text):
                d["intent"] = "policy" if d.get("kb") else "unclear"
            if d.get("action") == "transfer" and not HUMAN_RE.search(text) and sess["misses"] < 1:
                d["action"] = "none"
            if d.get("action") == "book" and sess.get("intent") != "book" and not re.search(r"\b(book|appointment)\b", text, re.I):
                d["action"] = "none"
        except Exception as e:  # slow, offline or malformed: keep the call going on rules
            sess["fallbacks"] += 1
            note = f"Local model didn't answer in time ({type(e).__name__}); the rules answered instead."
    s = sess["slots"]

    intent = d.get("intent") if d.get("intent") in INTENTS else "unclear"
    action = d.get("action", "none")
    reply = d.get("reply", "").strip()
    kb = kb_by_id(d.get("kb"))
    guard = {"ok": True, "text": "Reply uses only the knowledge base"}
    done = None

    # --- rules the code enforces whatever the model said -------------------------------------
    if HUMAN_RE.search(text):
        intent, action = "human", "transfer"
        if not reply or "connect" not in reply.lower():
            reply = "Of course. I'm connecting you to a member of our team now."
    if MONEY_RE.search(reply):
        guard = {"ok": False, "text": "Blocked a price in the reply and offered a callback instead"}
        sess["guard_blocks"] += 1
        reply = ("I'm not able to quote prices over the phone, because premiums depend on your details. "
                 "A licensed advisor can give you an exact quote. Would you like a callback?")
        intent, kb, action = "pricing", kb_by_id("pricing"), "none"
    if intent == "book" or (sess.get("intent") == "book" and action == "book"):
        intent = "book"
        if s.get("day") in ("Saturday", "Sunday"):
            action, reply = "none", f"We're closed on {s['day']}s. Could you do a weekday between 9 AM and 5 PM?"
            s.pop("day")
        elif s.get("time") and not (9 <= hour24(s["time"]) < 17):
            action, reply = "none", f"{s['time']} is outside office hours. Anything between 9 AM and 5 PM works."
            s.pop("time")
        else:
            missing = [k for k in ("name", "day", "time") if not s.get(k)]
            if missing:
                ask = {"name": "your name", "day": "which weekday suits you", "time": "what time"}
                if action == "book" or not reply or "?" not in reply:
                    lead = "I'd be glad to set that up. " if not any(s.get(k) for k in ("name", "day", "time")) else "Thanks. "
                    parts = [ask[m] for m in missing]
                    joined = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + (", and " if len(parts) > 2 else " and ") + parts[-1]
                    reply = lead + "Could I get " + joined + "?"
                action = "none"
            else:
                action = "book"
        kb = kb or kb_by_id("hours")
    if action == "callback" and not (s.get("name") or s.get("phone")):
        action = "none"
        reply = reply if "?" in reply else "Happy to arrange that. What's your name and the best number to reach you?"

    # misunderstanding counter -> escalate on the second miss in a row
    if intent == "unclear" or (d.get("confidence", 1) or 0) < 0.4:
        sess["misses"] += 1
        if sess["misses"] >= 2 and action != "transfer":
            action = "transfer"
            reply = "I'm sorry, I'm having trouble understanding. Let me connect you with someone from our team."
            guard = {"ok": True, "text": "Two misunderstandings in a row: handed to a person"}
    else:
        sess["misses"] = 0

    # --- actions (never the same one twice in a call) ------------------------------------------
    kinds = [a["type"] for a in sess["actions"]]
    if (action == "book" and "booked" in kinds) or (action == "callback" and "callback" in kinds):
        action = "end" if BYE_RE.search(text) else "none"
        if action == "none" and not reply:
            reply = "That's all taken care of. Is there anything else I can help with?"
    worded = False
    if action == "book":
        b = tool_book(sess, s)
        done = {"icon": "calendar-clock", "text": f"Booked {b['topic']} for {b['name']}, {b['day']} at {b['time']}",
                "ref": b["ref"]}
        reply = (f"You're all set, {b['name'].split()[0]}. I've booked a {b['topic']} with one of our licensed "
                 f"advisors on {b['day']} at {b['time']}. Your confirmation number is {b['ref'].replace('-', ' ')}. "
                 "Is there anything else I can help with?")
    elif action == "callback":
        c = tool_callback(sess, s, INTENTS.get(sess.get("intent") or intent, "Follow-up"))
        done = {"icon": "phone-forwarded", "text": f"Callback ticket for {c['name']} ({c['phone']})", "ref": c["ref"]}
        first = c["name"].split()[0] if c["name"] != "Caller" else ""
        reply = (f"Done{', ' + first if first else ''}. A licensed advisor will call you"
                 f"{' at ' + c['phone'] if c['phone'] != 'number on file' else ''} within one business day. "
                 "Is there anything else?")
        intent = "callback"
    elif action == "transfer":
        tr = tool_transfer(sess, "Caller asked for a person" if intent == "human" else "Agent couldn't help")
        done = {"icon": "user-check", "text": "Handed to a person, with a summary of the call", "ref": tr["ref"]}
        sess["ended"] = True
    elif action == "end":
        sess["ended"] = True

    if use_llm and done is None and guard["ok"] and d.get("by") == "rules" and action != "transfer" and reply:
        try:
            nr = llm_reword(sess, text, reply, kb)
            if nr:
                reply, worded = nr, True
        except Exception as e:
            sess["fallbacks"] += 1
            note = f"Local model didn't answer in time ({type(e).__name__}); used the draft reply."

    if intent not in ("goodbye", "unclear"):
        sess["intent"] = intent
    tts_prefetch(reply, AGENT_VOICE)
    sess["transcript"].append({"who": "agent", "text": reply})
    rec = finish(sess) if sess["ended"] else None
    return {
        "reply": reply, "ended": sess["ended"], "brain": sess["brain"], "note": note,
        "by": d.get("by", "rules"), "worded": worded,
        "latency_ms": int((time.time() - t0) * 1000),
        "intent": intent, "intent_label": INTENTS[intent], "confidence": round(float(d.get("confidence") or 0), 2),
        "kb": {"id": kb["id"], "title": kb["title"], "text": kb["text"]} if kb else None,
        "lookup": explain_lookup(text, kb, intent, action, d.get("by", "rules")),
        "action": done, "guard": guard, "slots": s, "record": rec,
    }


def finish(sess) -> dict:
    if sess.get("record"):
        return sess["record"]
    kinds = [a["type"] for a in sess["actions"]]
    outcome = ("Sent to a person" if "transferred" in kinds else "Booked" if "booked" in kinds else
               "Callback" if "callback" in kinds else
               "Answered" if any(t["who"] == "caller" for t in sess["transcript"]) and sess.get("intent") not in (None, "unclear")
               else "Hung up")
    rec = {"id": sess["id"], "at": sess["at"], "caller": sess["slots"].get("name") or sess.get("caller") or "Caller",
           "scenario": sess["scenario"], "intent": INTENTS.get(sess.get("intent") or "unclear"),
           "outcome": outcome, "turns": sum(1 for t in sess["transcript"] if t["who"] == "caller"),
           "seconds": int(time.time() - sess["started"]), "brain": sess["brain"],
           "fallbacks": sess["fallbacks"], "guard_blocks": sess["guard_blocks"],
           "refs": [a["ref"] for a in sess["actions"]], "transcript": sess["transcript"]}
    sess["record"] = rec
    sess["ended"] = True
    STORE.add("calls", rec)
    return rec


def end_call(sid: str) -> dict:
    return finish(SESSIONS[sid])


def overview() -> dict:
    d = STORE.data
    outs = [c["outcome"] for c in d["calls"]]
    return {"calls": d["calls"][::-1][:30], "bookings": d["bookings"][::-1][:10],
            "callbacks": d["callbacks"][::-1][:10], "transfers": d["transfers"][::-1][:10],
            "stats": {"calls": len(outs), "booked": outs.count("Booked"), "answered": outs.count("Answered"),
                      "callback": outs.count("Callback"), "person": outs.count("Sent to a person")}}


# ----------------------------------------------------------------------------------------------------
# Voice: Kokoro (open source, runs locally). Each reply is spoken as two pieces, the first sentence and
# the rest, so speech starts quickly and the rest is ready before the first sentence finishes.
# ----------------------------------------------------------------------------------------------------
TTS: dict = {"k": None, "lock": threading.Lock(), "cache": {}, "err": None}
SENT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])")


def chunks(text: str) -> list[str]:
    """Same split as the page's chunks(): first sentence, then everything else."""
    parts = [p for p in SENT_RE.split(text.strip()) if p]
    return parts[:1] + ([" ".join(parts[1:])] if len(parts) > 1 else [])


def speakable(t: str) -> str:
    t = re.sub(r"\b(BK|CB|TR)[ -](\d+)", lambda m: " ".join(m.group(1)) + ", " + " ".join(m.group(2)), t)
    t = re.sub(r"\b(\d{3})-(\d{4})\b", lambda m: " ".join(m.group(1)) + ", " + " ".join(m.group(2)), t)
    t = re.sub(r"\b(19|20)(\d\d)\b", lambda m: ("twenty" if m.group(1) == "20" else "nineteen") + " " + m.group(2), t)
    return t


def tts_load():
    try:
        from kokoro_onnx import Kokoro
        m, v = (VOICE_DIR / n for n in VOICE_FILES)
        if not (m.exists() and v.exists()):
            TTS["err"] = "voice model not downloaded (run with --get-voice)"
            return
        TTS["k"] = Kokoro(str(m), str(v))
    except ImportError:
        TTS["err"] = "kokoro-onnx not installed (pip install kokoro-onnx)"
    except Exception as e:
        TTS["err"] = f"{type(e).__name__}: {e}"


def tts_wav(text: str, voice: str) -> bytes:
    key = (text, voice)
    with TTS["lock"]:  # one synthesis at a time; a second request for the same text waits for the first
        if key in TTS["cache"]:
            return TTS["cache"][key]
        import numpy as np
        a, sr = TTS["k"].create(speakable(text), voice=voice, speed=1.0, lang="en-us")
        loud = np.where(np.abs(a) > 0.02)[0]
        if len(loud):  # trim silence so the words on screen line up with the sound
            a = a[max(0, loud[0] - int(0.02 * sr)): loud[-1] + int(0.08 * sr)]
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1), w.setsampwidth(2), w.setframerate(sr)
            w.writeframes((np.clip(a, -1, 1) * 32767).astype("<i2").tobytes())
        if len(TTS["cache"]) > 400:
            TTS["cache"].clear()
        TTS["cache"][key] = buf.getvalue()
        return TTS["cache"][key]


TTS["live"], TTS["live_lock"] = 0, threading.Lock()  # live requests in flight; the warm-up waits for them


def tts_live(text: str, voice: str) -> bytes:
    with TTS["live_lock"]:
        TTS["live"] += 1
    try:
        return tts_wav(text, voice)
    finally:
        with TTS["live_lock"]:
            TTS["live"] -= 1


def tts_prefetch(text: str, voice: str):
    """Start making a reply's audio now, so it is ready by the time the page asks for it."""
    if TTS["k"]:
        threading.Thread(target=lambda: [tts_live(c, voice) for c in chunks(text)], daemon=True).start()


def tts_warm(items: list[tuple[str, str]]):
    """Low priority: pre-make the dummy callers' lines, stepping aside whenever a live call needs the voice."""
    def run():
        for text, voice in items:
            for c in chunks(text):
                while TTS["live"]:
                    time.sleep(0.05)
                tts_wav(c, voice)
    if TTS["k"]:
        threading.Thread(target=run, daemon=True).start()


def get_voice():
    VOICE_DIR.mkdir(parents=True, exist_ok=True)
    for name, url in VOICE_FILES.items():
        dst = VOICE_DIR / name
        if dst.exists():
            print(f"  have {name}")
            continue
        print(f"  downloading {name} ...")
        urllib.request.urlretrieve(url, dst)
    print("Voice ready. Start the demo normally.")


# ----------------------------------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------------------------------
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        if self.path.startswith("/api/tts?"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            text, voice = q.get("t", [""])[0][:600], q.get("v", [AGENT_VOICE])[0]
            if not TTS["k"] or not text.strip() or not re.fullmatch(r"[a-z]{2}_[a-z]+", voice):
                return self._json({"error": "no voice"}, 404)
            b = tts_live(text, voice)
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "max-age=3600")
            self.end_headers()
            self.wfile.write(b)
        elif self.path in ("/", "/index.html") or self.path.startswith("/#"):
            b = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif self.path == "/api/info":
            ok = check_ollama()
            CFG["llm_ok"] = ok
            self._json({"business": BUSINESS, "agent": AGENT, "kb": KB, "scenarios": SCENARIOS,
                        "rules": [{"icon": i, "title": t, "text": x} for i, t, x in RULES],
                        "intents": INTENTS, "llm": ok and not CFG["scripted"], "model": CFG["model"],
                        "tts": bool(TTS["k"]), "tts_err": TTS["err"], "agent_voice": AGENT_VOICE})
        elif self.path == "/api/overview":
            self._json(overview())
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        try:
            b = self._body()
            if self.path == "/api/start":
                self._json(start_call(b.get("scenario"), b.get("brain", "llm")))
            elif self.path == "/api/turn":
                if b.get("session") not in SESSIONS:
                    return self._json({"error": "unknown call"}, 404)
                self._json(take_turn(b["session"], str(b.get("text", ""))[:500]))
            elif self.path == "/api/end":
                if b.get("session") not in SESSIONS:
                    return self._json({"error": "unknown call"}, 404)
                self._json(end_call(b["session"]))
            elif self.path == "/api/reset":
                STORE.reset()
                self._json({"ok": True})
            else:
                self._json({"error": "not found"}, 404)
        except Exception as e:
            self._json({"error": f"{type(e).__name__}: {e}"}, 500)


def warm_model():
    if check_ollama():
        try:
            body = json.dumps({"model": CFG["model"], "messages": [{"role": "user", "content": "hi"}],
                               "stream": False, "options": {"num_predict": 1}, "keep_alive": "30m"}).encode()
            urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:11434/api/chat", data=body,
                                   headers={"Content-Type": "application/json"}), timeout=60).read()
        except Exception:
            pass


def main():
    global STORE
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=8720)
    ap.add_argument("--model", default="qwen2.5:3b", help="Ollama model name")
    ap.add_argument("--scripted", action="store_true", help="never use the local model")
    ap.add_argument("--timeout", type=float, default=12.0, help="seconds to wait for the model per turn")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--get-voice", action="store_true", help="download the Kokoro voice model (~120 MB) and exit")
    ap.add_argument("--browser-voice", action="store_true", help="use the browser's voices instead of Kokoro")
    a = ap.parse_args()
    if a.get_voice:
        return get_voice()
    if not a.browser_voice:
        tts_load()
        tts_warm([(GREETING, AGENT_VOICE)] + [(line, sc["tts"]) for sc in SCENARIOS for line in sc["lines"]])
    else:
        TTS["err"] = "off (--browser-voice)"
    CFG.update(model=a.model, scripted=a.scripted, timeout=a.timeout)
    STORE = Store(STATE_FILE)
    if not a.scripted:
        threading.Thread(target=warm_model, daemon=True).start()
    url = f"http://127.0.0.1:{a.port}/"
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), H)
    llm = "off (--scripted)" if a.scripted else (f"{a.model} via Ollama" if check_ollama()
                                                else f"not found ({a.model}); scripted brain will answer")
    voice = "Kokoro (local)" if TTS["k"] else f"browser voices; Kokoro {TTS['err']}"
    print(f"AI receptionist demo: {url}\n  local model: {llm}\n  voice: {voice}\n  records: {STATE_FILE.relative_to(ROOT)}")
    if not a.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


# ----------------------------------------------------------------------------------------------------
# Page
# ----------------------------------------------------------------------------------------------------
PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Demo Insurance · AI Receptionist</title>
<style>
:root{--bg:#f5f4f0;--card:#fff;--ink:#1d1d1b;--mute:#6f6e69;--line:#e6e4de;--soft:#f1f0eb;
--green:#2f7d4f;--blue:#2c5fa8;--red:#b3362b;--amber:#a86a12;--violet:#6a48a8;--teal:#22767a;}
*{box-sizing:border-box}html,body{margin:0}body{background:var(--bg);color:var(--ink);
font:14px/1.5 ui-sans-serif,-apple-system,"Segoe UI",Inter,system-ui,sans-serif}
svg.i{width:16px;height:16px;vertical-align:-3px;flex:none}
header{display:flex;gap:16px;align-items:center;padding:14px 24px;background:var(--card);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5}
.logo{width:36px;height:36px;border-radius:10px;background:var(--ink);color:#fff;display:flex;align-items:center;justify-content:center}
.logo svg.i{width:20px;height:20px}
h1{font-size:16px;margin:0;font-weight:650}.sub{color:var(--mute);font-size:12.5px}
.sp{flex:1}
button,.pill{white-space:nowrap}header>*{flex:none}header>div:nth-child(2){flex:0 1 auto;min-width:0}
.rec svg.i{margin-right:5px}
button{font:inherit;border:1px solid var(--line);background:var(--card);border-radius:8px;padding:7px 12px;cursor:pointer;display:inline-flex;gap:7px;align-items:center;color:var(--ink)}
button:hover{border-color:#bbb}button:disabled{opacity:.45;cursor:default}
button.primary{background:var(--ink);color:#fff;border-color:var(--ink);font-weight:600}
button.danger{background:var(--red);color:#fff;border-color:var(--red);font-weight:600}
.pill{display:inline-flex;gap:6px;align-items:center;padding:3px 10px;border-radius:99px;font-size:12px;font-weight:600;background:var(--soft);color:var(--mute)}
.pill.ok{background:#e3f1e8;color:var(--green)}.pill.warn{background:#fbf0dc;color:var(--amber)}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:8px;overflow:hidden}
.seg button{border:0;border-radius:0;padding:6px 10px;font-size:12.5px}
.seg button.on{background:var(--ink);color:#fff}
main{padding:18px 24px 40px;display:grid;gap:18px;max-width:1400px;margin:0 auto}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px}
.card h2{font-size:12.5px;margin:0 0 12px;font-weight:650;text-transform:uppercase;letter-spacing:.06em;color:var(--mute);display:flex;gap:8px;align-items:center}
.card h2 small{text-transform:none;letter-spacing:0;font-weight:400}
/* start bar */
.start{display:grid;grid-template-columns:repeat(5,1fr);gap:10px}
.sc{text-align:left;display:flex;flex-direction:column;align-items:flex-start;gap:4px;padding:12px;border-radius:10px;min-height:86px}
.sc b{font-size:13.5px;display:flex;gap:7px;align-items:center}.sc span{font-size:12px;color:var(--mute)}
.sc .exp{margin-top:auto;font-size:11px;font-weight:600;color:var(--mute)}
.sc.me{background:var(--ink);color:#fff;border-color:var(--ink)}.sc.me span,.sc.me .exp{color:#cfcfca}
.sc.running{outline:2px solid var(--ink);outline-offset:1px}
@media (max-width:1000px){.start{grid-template-columns:repeat(2,1fr)}}
/* main grid */
.grid{display:grid;grid-template-columns:1.1fr 1fr;gap:18px}
@media (max-width:1000px){.grid{grid-template-columns:1fr}}
.callhead{display:flex;align-items:center;gap:10px;margin-bottom:10px}
.status{display:flex;gap:8px;align-items:center;font-weight:600}
.dot{width:9px;height:9px;border-radius:50%;background:#c9c6bd}
.dot.live{background:var(--green);box-shadow:0 0 0 0 rgba(47,125,79,.5);animation:pulse 1.6s infinite}
@keyframes pulse{70%{box-shadow:0 0 0 8px rgba(47,125,79,0)}100%{box-shadow:0 0 0 0 rgba(47,125,79,0)}}
.timer{font:600 13px ui-monospace,Menlo,monospace;color:var(--mute)}
.chat{height:470px;overflow:auto;display:flex;flex-direction:column;gap:10px;padding:6px 2px;scroll-behavior:smooth}
@keyframes in{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}
.typing{display:inline-flex;gap:3px}.typing i{width:6px;height:6px;border-radius:50%;background:#a9a79f;animation:b 1s infinite}
.typing i:nth-child(2){animation-delay:.15s}.typing i:nth-child(3){animation-delay:.3s}
@keyframes b{50%{transform:translateY(-4px);opacity:.5}}
.empty{margin:auto;text-align:center;color:var(--mute);max-width:340px}
.empty svg.i{width:34px;height:34px;color:#c9c6bd;margin-bottom:8px}
.inputbar{display:flex;gap:8px;margin-top:10px}
.inputbar input{flex:1;font:inherit;border:1px solid var(--line);border-radius:8px;padding:8px 12px}
.mic.on{background:var(--red);border-color:var(--red);color:#fff}
.hint{font-size:12px;color:var(--mute);margin-top:6px}
/* pipeline */
.pipe{display:grid;gap:8px}
.st{display:grid;grid-template-columns:34px 1fr;gap:10px;align-items:start;border:1.5px solid var(--line);border-radius:10px;padding:9px 11px;transition:all .25s;background:var(--card)}
.st .ic{width:34px;height:34px;border-radius:9px;background:var(--soft);display:flex;align-items:center;justify-content:center;color:var(--mute);transition:all .25s}
.st .t{font-weight:650;font-size:13px;display:flex;gap:8px;align-items:center}
.st .d{font-size:12.5px;color:var(--mute);min-height:19px}
.st.hot{border-color:var(--ink);background:#fffbe9}.st.hot .ic{background:var(--ink);color:#fff}
.st.done .ic{background:#e3f1e8;color:var(--green)}
.st.bad .ic{background:#fbe6e3;color:var(--red)}
.tag{font-size:11px;padding:1px 7px;border-radius:6px;background:var(--soft);color:var(--ink);font-weight:600}
.tag.g{background:#e3f1e8;color:var(--green)}.tag.r{background:#fbe6e3;color:var(--red)}.tag.b{background:#e4ecf7;color:var(--blue)}.tag.v{background:#efe9f8;color:var(--violet)}.tag.a{background:#fbf0dc;color:var(--amber)}
.facts{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-top:12px}
.fact{background:var(--soft);border-radius:8px;padding:7px 10px}.fact .l{font-size:11px;color:var(--mute)}.fact .v{font-weight:600;font-size:13px;min-height:19px}
.outcome{margin-top:12px;border-radius:10px;padding:12px 14px;display:none;gap:10px;align-items:center;font-weight:600}
.outcome.show{display:flex;animation:in .3s}
.outcome.Booked,.outcome.Answered{background:#e3f1e8;color:var(--green)}
.outcome.Callback{background:#e4ecf7;color:var(--blue)}
.outcome.person{background:#fbf0dc;color:var(--amber)}
.outcome.Hung{background:var(--soft);color:var(--mute)}
/* bottom */
.tiles{display:grid;grid-template-columns:repeat(5,1fr);gap:10px}
.tile{background:var(--soft);border-radius:10px;padding:10px 12px}.tile .l{font-size:12px;color:var(--mute);display:flex;gap:6px;align-items:center}
.tile .v{font:650 24px/1.2 ui-monospace,Menlo,monospace}
.lower{display:grid;grid-template-columns:1.4fr 1fr;gap:18px}
@media (max-width:1000px){.lower{grid-template-columns:1fr}.tiles{grid-template-columns:repeat(3,1fr)}.facts{grid-template-columns:repeat(2,1fr)}}
table{width:100%;border-collapse:collapse;font-size:12.5px}
th{text-align:left;font-weight:600;color:var(--mute);font-size:11.5px;padding:6px 8px;border-bottom:1px solid var(--line)}
td{padding:7px 8px;border-bottom:1px solid var(--soft);vertical-align:top}
tr.click{cursor:pointer}tr.click:hover td{background:#faf9f6}
.mono{font-family:ui-monospace,Menlo,monospace;font-size:12px}
.rec{display:grid;grid-template-columns:78px 1fr;gap:8px;padding:7px 0;border-bottom:1px solid var(--soft);font-size:12.5px}
.muted{color:var(--mute)}
/* modal */
.ov{position:fixed;inset:0;background:rgba(20,20,18,.45);display:none;align-items:center;justify-content:center;z-index:20;padding:20px}
.ov.show{display:flex}
.modal{background:var(--card);border-radius:14px;max-width:860px;width:100%;max-height:88vh;overflow:auto;padding:22px 24px;position:relative}
.modal h3{margin:0 0 4px;font-size:18px}.modal .x{position:absolute;right:14px;top:14px;border:0;padding:6px}
.kb{display:grid;grid-template-columns:repeat(2,1fr);gap:10px;margin-top:12px}
.kbe{border:1px solid var(--line);border-radius:10px;padding:10px 12px;font-size:13px}.kbe b{display:block;margin-bottom:3px}
.kbe .kw{font-size:11px;color:var(--mute);margin-top:6px}
.rules{display:grid;gap:8px;margin-top:12px}
.rule{display:grid;grid-template-columns:30px 1fr;gap:10px;align-items:start;font-size:13px}
.rule .ic{width:30px;height:30px;border-radius:8px;background:var(--soft);display:flex;align-items:center;justify-content:center}
.flowc{display:flex;align-items:stretch;gap:6px;margin:16px 0 8px;flex-wrap:wrap}
.fn{flex:1;min-width:120px;border:1.5px solid var(--line);border-radius:10px;padding:10px;text-align:center;font-size:12.5px}
.fn b{display:block;font-size:13px;margin:4px 0 2px}.fn svg.i{width:20px;height:20px}
.arrow{display:flex;align-items:center;color:var(--mute)}
.cmp{width:100%;margin-top:14px}.cmp td,.cmp th{font-size:12.5px}
.tabs{display:flex;gap:6px;margin:14px 0 4px}
.tabs button.on{background:var(--ink);color:#fff;border-color:var(--ink)}
/* tones */
.t-blue{--tone:var(--blue);--tbg:#e4ecf7}.t-violet{--tone:var(--violet);--tbg:#efe9f8}.t-teal{--tone:var(--teal);--tbg:#ddefee}
.t-amber{--tone:var(--amber);--tbg:#fbf0dc}.t-green{--tone:var(--green);--tbg:#e3f1e8}.t-red{--tone:var(--red);--tbg:#fbe6e3}.t-ink{--tone:var(--ink);--tbg:var(--soft)}
.tile .l svg.i,.card h2 svg.i{color:var(--mute)}
.sc .si{width:30px;height:30px;border-radius:9px;display:grid;place-items:center;background:var(--tbg);color:var(--tone);margin-bottom:4px}
.sc.me .si{background:rgba(255,255,255,.14);color:#fff}
.sc b{font-size:13.5px}
/* chat */
.msg{display:flex;gap:9px;align-items:flex-end;max-width:88%;animation:in .25s ease-out both}
.msg.agent{align-self:flex-start}.msg.caller{align-self:flex-end;flex-direction:row-reverse}
.av{width:30px;height:30px;border-radius:50%;flex:none;display:grid;place-items:center;font-size:11.5px;font-weight:700;background:var(--tbg);color:var(--tone)}
.msg.agent .av{background:var(--ink);color:#fff}.av svg.i{width:15px;height:15px}
.bub{padding:9px 13px;border-radius:16px;font-size:14.5px;line-height:1.5;min-width:64px}
.msg.agent .bub{background:var(--soft);border-bottom-left-radius:5px}
.msg.caller .bub{background:#e8eef8;border-bottom-right-radius:5px}
.bub .who{font-size:11px;font-weight:650;color:var(--mute);margin-bottom:2px;display:flex;gap:6px;align-items:center}
.tx .w{visibility:hidden;opacity:0}.tx .w.on{visibility:visible;opacity:1;transition:opacity .2s ease-out}
@keyframes wf{from{opacity:0}to{opacity:1}}
.tx .interim{color:var(--mute)}
.eq{display:none;gap:2px;align-items:flex-end;height:11px}.eq i{width:2.5px;background:var(--green);border-radius:2px;animation:eq .9s ease-in-out infinite}
.eq i:nth-child(2){animation-delay:.15s}.eq i:nth-child(3){animation-delay:.3s}.eq i:nth-child(4){animation-delay:.45s}
@keyframes eq{0%,100%{height:3px}50%{height:11px}}
.speaking .eq,.listening .eq{display:inline-flex}.listening .eq i{background:var(--red)}
.msg.sys{align-self:center;max-width:none;color:var(--mute);font-size:12px;padding:2px;display:flex;gap:6px;align-items:center;text-align:center}
.msg.sys.bad{color:var(--red)}.msg.sys.good{color:var(--green)}
/* pipeline */
.st .ic svg.i{width:17px;height:17px}
.st.done .ic{background:var(--tbg);color:var(--tone)}
.st.hot{border-color:var(--tone);background:color-mix(in srgb,var(--tbg) 45%,#fff)}.st.hot .ic{background:var(--tone);color:#fff}
.st.bad{border-color:var(--red)}
mark{background:#fff0b8;color:inherit;border-radius:4px;padding:0 3px}
.lk{color:var(--ink)}.lk b{font-weight:650}
.lkq{margin-top:5px;border-left:3px solid var(--teal);background:#f3f9f8;padding:6px 10px;border-radius:0 8px 8px 0;color:var(--ink);font-size:12.5px}
.lkq small{display:block;font-size:10.5px;font-weight:700;letter-spacing:.05em;text-transform:uppercase;color:var(--teal);margin-bottom:1px}
.lkw{margin-top:4px;font-size:12px}
.tag.t{background:#ddefee;color:var(--teal)}
/* slides */
.ov{backdrop-filter:blur(5px);-webkit-backdrop-filter:blur(5px)}
.modal.slides{max-width:940px;padding:0;border-radius:20px;box-shadow:0 24px 80px rgba(0,0,0,.25)}
.mtop{display:flex;align-items:center;gap:14px;padding:16px 22px;border-bottom:1px solid var(--soft)}
.mtop .steps{display:flex;gap:6px;flex:1}.mtop .steps button{border:0;padding:0;height:6px;flex:1;max-width:70px;border-radius:3px;background:var(--line)}
.mtop .steps button.on{background:var(--ink)}
.mtop .x{position:static;border:0;padding:6px;border-radius:8px;color:var(--mute);background:transparent}
.slide{display:none;padding:26px 34px 8px;min-height:470px}.slide.on{display:block;animation:in .3s ease-out}
.kicker{font-size:12px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--mute)}
.slide h2{font-size:25px;letter-spacing:-.02em;margin:4px 0 6px;line-height:1.2}
.slide .lead{color:var(--mute);font-size:15px;margin:0 0 22px;max-width:720px}
.flowrow{display:flex;align-items:stretch;gap:10px;justify-content:center}
.box{flex:1;min-width:0;max-width:250px;border:1.5px solid var(--line);border-radius:14px;padding:16px;text-align:center;background:#fff}
.box .bi,.n .bi,.side .bi{width:46px;height:46px;border-radius:12px;display:grid;place-items:center;margin:0 auto 10px;background:var(--tbg);color:var(--tone)}
.box .bi svg.i,.n .bi svg.i,.side .bi svg.i{width:23px;height:23px}
.box b{display:block;font-size:14.5px}.box span{display:block;font-size:12.5px;color:var(--mute);margin-top:3px;line-height:1.4}
.box.hl{border-color:var(--tone);box-shadow:0 0 0 4px color-mix(in srgb,var(--tone) 12%,transparent)}
.flowrow .arrow,.ex .arrow{display:grid;place-items:center;color:#b6b3aa}
.chips{display:flex;gap:8px;flex-wrap:wrap;justify-content:center;margin-top:20px}
.chips .c{display:inline-flex;align-items:center;gap:7px;padding:7px 13px;border-radius:99px;font-size:13px;font-weight:600;background:var(--tbg);color:var(--tone)}
.note{text-align:center;color:var(--mute);font-size:13px;margin-top:16px}
.loop5{display:flex;align-items:flex-start;gap:4px}
.loop5 .n{flex:1;text-align:center}.loop5 .n .bi{width:56px;height:56px;border-radius:50%;border:2px solid color-mix(in srgb,var(--tone) 30%,transparent)}
.loop5 .n b{font-size:14px;display:block}.loop5 .n span{font-size:12.5px;color:var(--mute);display:block;max-width:150px;margin:3px auto 0;line-height:1.4}
.loop5 .ar{color:#b6b3aa;padding-top:18px}
.ex{display:grid;grid-template-columns:1fr 26px 1fr 26px 1.25fr;gap:8px;align-items:stretch}
.exb{border:1.5px solid var(--line);border-radius:14px;padding:12px 14px;font-size:13.5px;line-height:1.45;background:#fff}
.exb .kicker{font-size:10.5px;margin-bottom:6px;display:flex;gap:6px;align-items:center;color:var(--tone)}
.exb.hl{border-color:var(--tone)}
.exsay{margin-top:12px;display:flex;gap:10px;align-items:center;justify-content:center;font-size:13.5px}
.exsay .bub{background:var(--soft);max-width:560px}
.sides{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.side{border:1.5px solid var(--line);border-radius:14px;padding:16px 18px}.side .bi{margin:0 0 10px}
.side h4{margin:0 0 2px;font-size:16px}.side .sub{margin-bottom:10px}
.side ul{margin:0;padding:0;list-style:none;display:grid;gap:7px}.side li{display:flex;gap:8px;font-size:13.5px;line-height:1.4}
.side li svg.i{color:var(--tone);margin-top:2px}
.vs{display:grid;grid-template-columns:120px 1fr 1fr;border:1px solid var(--line);border-radius:12px;overflow:hidden;font-size:13px}
.vs>div{padding:9px 12px;border-top:1px solid var(--soft)}.vs>div:nth-child(-n+3){border-top:0;font-weight:650;font-size:12px;color:var(--mute);background:#faf9f6}
.vs .k{font-weight:650;display:flex;gap:7px;align-items:center}.vs .k svg.i{color:var(--mute)}
.mfoot{display:flex;align-items:center;justify-content:space-between;padding:14px 22px 18px}
.mfoot .cnt{color:var(--mute);font-size:12.5px}
.mfoot .go{background:var(--ink);color:#fff;border-color:var(--ink);font-weight:600}
</style></head><body>
<header>
  <div class="logo" data-i="headset"></div>
  <div><h1>Demo Insurance · AI Receptionist</h1>
  <div class="sub">A voice agent that answers the phone, finds the answer, takes the action, and hands off to a person when it should.</div></div>
  <div class="sp"></div>
  <span class="pill" id="brainPill"></span>
  <div class="seg" title="Which brain answers"><button id="bLLM" class="on">Local AI</button><button id="bScr">Scripted</button></div>
  <button id="sound" title="Speak out loud"></button>
  <button id="howBtn"><span data-i="info"></span>How it works</button>
  <button id="kbBtn"><span data-i="book-open"></span>Knowledge &amp; rules</button>
</header>
<main>
  <section class="card">
    <h2><span data-i="phone-incoming"></span>Start a call <small>Pick a dummy caller, or talk to it yourself</small></h2>
    <div class="start" id="start"></div>
  </section>

  <div class="grid">
    <section class="card">
      <div class="callhead">
        <div class="status"><span class="dot" id="dot"></span><span id="statusTxt">No call</span></div>
        <span class="timer" id="timer"></span><div class="sp"></div>
        <button class="danger" id="hang" disabled><span data-i="phone-off"></span>Hang up</button>
      </div>
      <div class="chat" id="chat"><div class="empty"><span data-i="phone"></span><div>Pick a caller above to start.<br>The conversation appears here, and is spoken out loud.</div></div></div>
      <div class="inputbar" id="inputbar" style="display:none">
        <button class="mic" id="mic"><span data-i="mic"></span>Hold to talk</button>
        <input id="txt" placeholder="…or type what the caller says, then press Enter" autocomplete="off">
        <button id="send"><span data-i="send"></span></button>
      </div>
      <div class="hint" id="hint"></div>
    </section>

    <section class="card">
      <h2><span data-i="bot"></span>What the agent is doing <small id="lat"></small></h2>
      <div class="pipe" id="pipe"></div>
      <div class="facts">
        <div class="fact"><div class="l">Caller</div><div class="v" id="fName">—</div></div>
        <div class="fact"><div class="l">Wants</div><div class="v" id="fIntent">—</div></div>
        <div class="fact"><div class="l">Day / time</div><div class="v" id="fWhen">—</div></div>
        <div class="fact"><div class="l">Phone</div><div class="v" id="fPhone">—</div></div>
      </div>
      <div class="outcome" id="outcome"></div>
    </section>
  </div>

  <section class="card">
    <h2><span data-i="chart-column"></span>Today's calls <small>every call ends as one record</small><div class="sp"></div><button id="reset" style="font-size:12px;padding:4px 10px"><span data-i="refresh-cw"></span>Clear</button></h2>
    <div class="tiles" id="tiles"></div>
    <div class="lower" style="margin-top:14px">
      <div><table><thead><tr><th>Time</th><th>Caller</th><th>Wanted</th><th>Outcome</th><th>Turns</th><th>Brain</th></tr></thead><tbody id="log"></tbody></table></div>
      <div id="records"></div>
    </div>
  </section>
</main>

<div class="ov" id="howOv" role="dialog" aria-modal="true" aria-label="How it works"><div class="modal slides">
  <div class="mtop"><div class="steps" id="howDots"></div><button class="x" data-close title="Close"><span data-i="x"></span></button></div>

  <div class="slide on">
    <div class="kicker">1 · The idea</div>
    <h2>An AI receptionist that answers the phone for a small business</h2>
    <p class="lead">Ava picks up every call for a demo insurance agency. She answers questions from what the business has written down, books appointments, and hands the call to a person when she should.</p>
    <div class="flowrow">
      <div class="box t-blue"><div class="bi"><span data-i="phone-incoming"></span></div><b>A customer calls</b><span>with a question, a booking, a claim, or a complaint</span></div>
      <div class="arrow"><span data-i="arrow-right"></span></div>
      <div class="box t-ink hl"><div class="bi"><span data-i="headset"></span></div><b>Ava answers</b><span>listens, understands, looks it up, acts, and replies out loud</span></div>
      <div class="arrow"><span data-i="arrow-right"></span></div>
      <div class="box t-green"><div class="bi"><span data-i="circle-check-big"></span></div><b>Every call ends in an outcome</b><span>and leaves a record the team can see</span></div>
    </div>
    <div class="chips">
      <span class="c t-green"><span data-i="calendar-check"></span>Booked</span>
      <span class="c t-green"><span data-i="circle-check-big"></span>Answered</span>
      <span class="c t-blue"><span data-i="phone-forwarded"></span>Callback arranged</span>
      <span class="c t-amber"><span data-i="user-check"></span>Sent to a person</span>
    </div>
    <p class="note">The four dummy callers each end in one of these.</p>
  </div>

  <div class="slide">
    <div class="kicker">2 · Every time the caller speaks</div>
    <h2>Five steps, in about a second</h2>
    <p class="lead">The right-hand panel lights these up live during a call, so you can see what the agent is doing at each moment.</p>
    <div class="loop5">
      <div class="n t-blue"><div class="bi"><span data-i="audio-lines"></span></div><b>Listen</b><span>the caller's speech becomes text</span></div><div class="ar"><span data-i="chevron-right"></span></div>
      <div class="n t-violet"><div class="bi"><span data-i="lightbulb"></span></div><b>Understand</b><span>what do they want? a booking, a claim, a price…</span></div><div class="ar"><span data-i="chevron-right"></span></div>
      <div class="n t-teal"><div class="bi"><span data-i="file-search"></span></div><b>Look up</b><span>finds the one entry in the knowledge base that answers it</span></div><div class="ar"><span data-i="chevron-right"></span></div>
      <div class="n t-amber"><div class="bi"><span data-i="zap"></span></div><b>Act</b><span>books, arranges a callback, or hands to a person</span></div><div class="ar"><span data-i="chevron-right"></span></div>
      <div class="n t-green"><div class="bi"><span data-i="shield-check"></span></div><b>Check &amp; reply</b><span>rules check the reply, then it's spoken</span></div>
    </div>
    <div class="exsay" style="margin-top:34px"><div class="bub" style="max-width:720px;font-size:13.5px"><b>Example.</b> Marcus says <i>“How long does it take to hear back?”</i> Ava <b>hears</b> the words, <b>understands</b> it's a claim question, <b>looks up</b> the claim timeline, needs <b>no action</b>, checks the reply has no made-up facts, and <b>says</b> it out loud.</div></div>
  </div>

  <div class="slide">
    <div class="kicker">3 · The look-up step, explained</div>
    <h2>It only says what the business has written down</h2>
    <p class="lead">The knowledge base is <b id="howKbN">8</b> short entries: office hours, how to file a claim, payments, and so on. Each entry has trigger words. The caller's words are matched against them, and the best entry is the only fact Ava may use in her answer.</p>
    <div class="ex">
      <div class="exb t-blue"><div class="kicker"><span data-i="audio-lines"></span>The caller says</div>“Okay. And <mark>how long</mark> does it usually take to <mark>hear back</mark>?”</div>
      <div class="arrow"><span data-i="arrow-right"></span></div>
      <div class="exb t-teal"><div class="kicker"><span data-i="file-search"></span>Words matched</div><mark>how long</mark> <mark>hear back</mark><div class="muted" style="font-size:12.5px;margin-top:6px">checked against all the entries; one fits</div></div>
      <div class="arrow"><span data-i="arrow-right"></span></div>
      <div class="exb t-teal hl"><div class="kicker"><span data-i="book-open"></span>Entry found: Claim timeline</div>An adjuster contacts you within 2 business days of a claim being filed. Most simple auto claims are settled within 10 business days.</div>
    </div>
    <div class="exsay"><span class="av" style="background:var(--ink);color:#fff;width:30px;height:30px;border-radius:50%;display:grid;place-items:center"><span data-i="headset"></span></span><div class="bub">“An adjuster will contact you within 2 business days of filing, and most simple auto claims are settled within 10 business days. Anything else?”</div></div>
    <p class="note">If nothing matches, Ava says she doesn't know and offers a callback. She never makes an answer up. You can see every entry under <b>Knowledge &amp; rules</b>.</p>
  </div>

  <div class="slide">
    <div class="kicker">4 · Who decides what</div>
    <h2>The rules decide. The AI does the talking.</h2>
    <p class="lead">A small AI model is good at sounding natural but unreliable at decisions. So it isn't allowed to make any.</p>
    <div class="sides">
      <div class="side t-ink"><div class="bi"><span data-i="scale"></span></div><h4>Rules (plain code)</h4><div class="sub muted">Decide every action, so the important things are always right</div>
        <ul><li><span data-i="check"></span>Book only on a weekday, 9 AM to 5 PM, with a name</li><li><span data-i="check"></span>Never quote a price, however hard the caller pushes</li><li><span data-i="check"></span>Hand to a person the moment the caller asks</li><li><span data-i="check"></span>Two misunderstandings in a row, then a person</li></ul></div>
      <div class="side t-violet"><div class="bi"><span data-i="sparkles"></span></div><h4>Local AI (Qwen 2.5, 3B)</h4><div class="sub muted">Runs on this laptop, nothing goes to the cloud</div>
        <ul><li><span data-i="check"></span>Words each reply so it sounds like a person</li><li><span data-i="check"></span>Handles questions the rules don't recognise</li><li><span data-i="check"></span>Its wording is fact-checked: if it changes a number, a day or a price, the original reply is used</li></ul></div>
    </div>
  </div>

  <div class="slide">
    <div class="kicker">5 · This demo vs the real thing</div>
    <h2>Everything here is free and open source</h2>
    <p class="lead">It runs entirely on this laptop. A production version swaps each piece for its server-side equivalent; the design stays the same.</p>
    <div class="vs">
      <div></div><div>This demo</div><div>A production version</div>
      <div class="k"><span data-i="phone"></span>Phone line</div><div>The browser, or dummy callers</div><div>A real number, through a SIP line</div>
      <div class="k"><span data-i="audio-lines"></span>Listening</div><div>Chrome's speech recognition</div><div>Whisper, an open-source model, on a server</div>
      <div class="k"><span data-i="mic"></span>Voice</div><div id="howVoice">Kokoro, an open-source voice model, on this laptop</div><div>The same model on a GPU, streamed</div>
      <div class="k"><span data-i="sparkles"></span>Brain</div><div>A small open model (Ollama), with a scripted backup</div><div>A larger open model on a GPU</div>
      <div class="k"><span data-i="book-open"></span>Knowledge</div><div>A handful of short entries</div><div>The business's own documents, searched automatically</div>
      <div class="k"><span data-i="zap"></span>Actions</div><div>Booking, callback and hand-off, saved to a file</div><div>A real calendar, CRM and call transfer</div>
    </div>
  </div>

  <div class="mfoot"><button id="howPrev"><span data-i="chevron-left"></span>Back</button><span class="cnt" id="howCnt"></span><button class="go" id="howNext">Next<span data-i="chevron-right"></span></button></div>
</div></div>

<div class="ov" id="kbOv"><div class="modal">
  <button class="x" data-close><span data-i="x"></span></button>
  <h3>Knowledge &amp; rules</h3><div class="muted">This is everything the agent knows, and the rules it can't break.</div>
  <div class="tabs"><button class="on" data-tab="k">Knowledge base</button><button data-tab="r">Rules</button><button data-tab="c">Dummy callers</button></div>
  <div id="tabK" class="kb"></div><div id="tabR" class="rules" style="display:none"></div><div id="tabC" style="display:none"></div>
</div></div>

<div class="ov" id="recOv"><div class="modal">
  <button class="x" data-close><span data-i="x"></span></button>
  <div id="recBody"></div>
</div></div>

<script>
const ICONS={"arrow-right": "<path d=\"M5 12h14\" /> <path d=\"m12 5 7 7-7 7\" />", "audio-lines": "<path d=\"M2 10v3\" /> <path d=\"M6 6v11\" /> <path d=\"M10 3v18\" /> <path d=\"M14 8v7\" /> <path d=\"M18 5v13\" /> <path d=\"M22 10v3\" />", "book-open": "<path d=\"M12 7v14\" /> <path d=\"M3 18a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h5a4 4 0 0 1 4 4 4 4 0 0 1 4-4h5a1 1 0 0 1 1 1v13a1 1 0 0 1-1 1h-6a3 3 0 0 0-3 3 3 3 0 0 0-3-3z\" />", "bot": "<path d=\"M12 8V4H8\" /> <rect width=\"16\" height=\"12\" x=\"4\" y=\"8\" rx=\"2\" /> <path d=\"M2 14h2\" /> <path d=\"M20 14h2\" /> <path d=\"M15 13v2\" /> <path d=\"M9 13v2\" />", "calendar-check": "<path d=\"M8 2v3\" /> <path d=\"M16 2v3\" /> <rect x=\"3\" y=\"3\" width=\"18\" height=\"18\" rx=\"2\" /> <path d=\"M3 9h18\" /> <path d=\"m9 15 2 2 4-4\" />", "calendar-clock": "<path d=\"M21 7.5V6a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h3.5\" /> <path d=\"M16 2v4\" /> <path d=\"M8 2v4\" /> <path d=\"M3 10h5\" /> <path d=\"M17.5 17.5 16 16.3V14\" /> <circle cx=\"16\" cy=\"16\" r=\"6\" />", "chart-column": "<path d=\"M3 3v16a2 2 0 0 0 2 2h16\" /> <path d=\"M18 17V9\" /> <path d=\"M13 17V5\" /> <path d=\"M8 17v-3\" />", "check": "<path d=\"M20 6 9 17l-5-5\" />", "chevron-left": "<path d=\"m15 18-6-6 6-6\" />", "chevron-right": "<path d=\"m9 18 6-6-6-6\" />", "circle-check-big": "<path d=\"M21.801 10A10 10 0 1 1 17 3.335\" /> <path d=\"m9 11 3 3L22 4\" />", "circle-help": "<circle cx=\"12\" cy=\"12\" r=\"10\" /> <path d=\"M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3\" /> <path d=\"M12 17h.01\" />", "file-cog": "<path d=\"M14 2v4a2 2 0 0 0 2 2h4\" /> <path d=\"m3.2 12.9-.9-.4\" /> <path d=\"m3.2 15.1-.9.4\" /> <path d=\"M4.677 21.5a2 2 0 0 0 1.313.5H18a2 2 0 0 0 2-2V7l-5-5H6a2 2 0 0 0-2 2v2.5\" /> <path d=\"m4.9 11.2-.4-.9\" /> <path d=\"m4.9 16.8-.4.9\" /> <path d=\"m7.5 10.3-.4.9\" /> <path d=\"m7.5 17.7-.4-.9\" /> <path d=\"m9.7 12.5-.9.4\" /> <path d=\"m9.7 15.5-.9-.4\" /> <circle cx=\"6\" cy=\"14\" r=\"3\" />", "file-search": "<path d=\"M6 22a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h8a2.4 2.4 0 0 1 1.704.706l3.588 3.588A2.4 2.4 0 0 1 20 8v12a2 2 0 0 1-2 2z\" /> <path d=\"M14 2v5a1 1 0 0 0 1 1h5\" /> <circle cx=\"11.5\" cy=\"14.5\" r=\"2.5\" /> <path d=\"M13.3 16.3 15 18\" />", "file-text": "<path d=\"M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z\" /> <path d=\"M14 2v4a2 2 0 0 0 2 2h4\" /> <path d=\"M10 9H8\" /> <path d=\"M16 13H8\" /> <path d=\"M16 17H8\" />", "headset": "<path d=\"M3 11h3a2 2 0 0 1 2 2v3a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-5Zm0 0a9 9 0 1 1 18 0m0 0v5a2 2 0 0 1-2 2h-1a2 2 0 0 1-2-2v-3a2 2 0 0 1 2-2h3Z\" /> <path d=\"M21 16v2a4 4 0 0 1-4 4h-5\" />", "info": "<circle cx=\"12\" cy=\"12\" r=\"10\" /> <path d=\"M12 16v-4\" /> <path d=\"M12 8h.01\" />", "lightbulb": "<path d=\"M15 14c.2-1 .7-1.7 1.5-2.5 1-.9 1.5-2.2 1.5-3.5A6 6 0 0 0 6 8c0 1 .2 2.2 1.5 3.5.7.7 1.3 1.5 1.5 2.5\" /> <path d=\"M9 18h6\" /> <path d=\"M10 22h4\" />", "lock": "<rect width=\"18\" height=\"11\" x=\"3\" y=\"11\" rx=\"2\" ry=\"2\" /> <path d=\"M7 11V7a5 5 0 0 1 10 0v4\" />", "mic-off": "<line x1=\"2\" x2=\"22\" y1=\"2\" y2=\"22\" /> <path d=\"M18.89 13.23A7.12 7.12 0 0 0 19 12v-2\" /> <path d=\"M5 10v2a7 7 0 0 0 12 5\" /> <path d=\"M15 9.34V5a3 3 0 0 0-5.68-1.33\" /> <path d=\"M9 9v3a3 3 0 0 0 5.12 2.12\" /> <line x1=\"12\" x2=\"12\" y1=\"19\" y2=\"22\" />", "mic": "<path d=\"M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z\" /> <path d=\"M19 10v2a7 7 0 0 1-14 0v-2\" /> <line x1=\"12\" x2=\"12\" y1=\"19\" y2=\"22\" />", "phone-forwarded": "<polyline points=\"18 2 22 6 18 10\" /> <line x1=\"14\" x2=\"22\" y1=\"6\" y2=\"6\" /> <path d=\"M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72 12.84 12.84 0 0 0 .7 2.81 2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45 12.84 12.84 0 0 0 2.81.7A2 2 0 0 1 22 16.92z\" />", "phone-incoming": "<polyline points=\"16 2 16 8 22 8\" /> <line x1=\"22\" x2=\"16\" y1=\"2\" y2=\"8\" /> <path d=\"M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72 12.84 12.84 0 0 0 .7 2.81 2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45 12.84 12.84 0 0 0 2.81.7A2 2 0 0 1 22 16.92z\" />", "phone-off": "<path d=\"M10.68 13.31a16 16 0 0 0 3.41 2.6l1.27-1.27a2 2 0 0 1 2.11-.45 12.84 12.84 0 0 0 2.81.7 2 2 0 0 1 1.72 2v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.42 19.42 0 0 1-3.33-2.67m-2.67-3.34a19.79 19.79 0 0 1-3.07-8.63A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72 12.84 12.84 0 0 0 .7 2.81 2 2 0 0 1-.45 2.11L8.09 9.91\" /> <line x1=\"22\" x2=\"2\" y1=\"2\" y2=\"22\" />", "phone": "<path d=\"M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72 12.84 12.84 0 0 0 .7 2.81 2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45 12.84 12.84 0 0 0 2.81.7A2 2 0 0 1 22 16.92z\" />", "refresh-cw": "<path d=\"M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8\" /> <path d=\"M21 3v5h-5\" /> <path d=\"M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16\" /> <path d=\"M8 16H3v5\" />", "scale": "<path d=\"M12 3v18\" /> <path d=\"m19 8 3 8a5 5 0 0 1-6 0zV7\" /> <path d=\"M3 7h1a17 17 0 0 0 8-2 17 17 0 0 0 8 2h1\" /> <path d=\"m5 8 3 8a5 5 0 0 1-6 0zV7\" /> <path d=\"M7 21h10\" />", "send": "<path d=\"M14.536 21.686a.5.5 0 0 0 .937-.024l6.5-19a.496.496 0 0 0-.635-.635l-19 6.5a.5.5 0 0 0-.024.937l7.93 3.18a2 2 0 0 1 1.112 1.11z\" /> <path d=\"m21.854 2.147-10.94 10.939\" />", "shield-check": "<path d=\"M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z\" /> <path d=\"m9 12 2 2 4-4\" />", "sparkles": "<path d=\"M11.017 2.814a1 1 0 0 1 1.966 0l1.051 5.558a2 2 0 0 0 1.594 1.594l5.558 1.051a1 1 0 0 1 0 1.966l-5.558 1.051a2 2 0 0 0-1.594 1.594l-1.051 5.558a1 1 0 0 1-1.966 0l-1.051-5.558a2 2 0 0 0-1.594-1.594l-5.558-1.051a1 1 0 0 1 0-1.966l5.558-1.051a2 2 0 0 0 1.594-1.594z\" /> <path d=\"M20 2v4\" /> <path d=\"M22 4h-4\" /> <circle cx=\"4\" cy=\"20\" r=\"2\" />", "triangle-alert": "<path d=\"m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3\" /> <path d=\"M12 9v4\" /> <path d=\"M12 17h.01\" />", "user-check": "<path d=\"M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2\" /> <circle cx=\"9\" cy=\"7\" r=\"4\" /> <polyline points=\"16 11 18 13 22 9\" />", "x": "<path d=\"M18 6 6 18\" /> <path d=\"m6 6 12 12\" />", "zap": "<path d=\"M4 14a1 1 0 0 1-.78-1.63l9.9-10.2a.5.5 0 0 1 .86.46l-1.92 6.02A1 1 0 0 0 13 10h7a1 1 0 0 1 .78 1.63l-9.9 10.2a.5.5 0 0 1-.86-.46l1.92-6.02A1 1 0 0 0 11 14z\" />", "volume-2": "<path d=\"M11 4.702a.705.705 0 0 0-1.203-.498L6.413 7.587A1.4 1.4 0 0 1 5.416 8H3a1 1 0 0 0-1 1v6a1 1 0 0 0 1 1h2.416a1.4 1.4 0 0 1 .997.413l3.383 3.384A.705.705 0 0 0 11 19.298z\" /> <path d=\"M16 9a5 5 0 0 1 0 6\" /> <path d=\"M19.364 18.364a9 9 0 0 0 0-12.728\" />", "volume-x": "<path d=\"M11 4.702a.705.705 0 0 0-1.203-.498L6.413 7.587A1.4 1.4 0 0 1 5.416 8H3a1 1 0 0 0-1 1v6a1 1 0 0 0 1 1h2.416a1.4 1.4 0 0 1 .997.413l3.383 3.384A.705.705 0 0 0 11 19.298z\" /> <line x1=\"22\" x2=\"16\" y1=\"9\" y2=\"15\" /> <line x1=\"16\" x2=\"22\" y1=\"9\" y2=\"15\" />"};
const ic=(n,cls)=>`<svg class="i ${cls||''}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${ICONS[n]||ICONS['circle-help']}</svg>`;
const $=s=>document.querySelector(s);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function paintIcons(root){(root||document).querySelectorAll('[data-i]').forEach(e=>{e.innerHTML=ic(e.dataset.i)+e.innerHTML;e.removeAttribute('data-i')})}
paintIcons();
const api=(p,b)=>fetch(p,b?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)}:{}).then(r=>r.json());
const sleep=ms=>new Promise(r=>setTimeout(r,ms));

let INFO=null, call=null, brain='llm', sound=true, busy=false, runId=0, tick=null;
const TONES={booking:'t-green',claim:'t-blue',pricing:'t-violet',angry:'t-amber'};
const initials=n=>String(n||'?').split(/\s+/).map(w=>w[0]).join('').slice(0,2).toUpperCase();

/* ---------- chat bubbles ---------- */
const chatEl=()=>$('#chat');
function scrollChat(){const c=chatEl();c.scrollTop=c.scrollHeight}
function sysMsg(html,cls){const c=chatEl();const e=c.querySelector('.empty');if(e)e.remove();
  const d=document.createElement('div');d.className='msg sys '+(cls||'');d.innerHTML=html;c.appendChild(d);scrollChat();return d}
function bubble(who){
  const c=chatEl();const e=c.querySelector('.empty');if(e)e.remove();
  const d=document.createElement('div');d.className='msg '+who;
  const tone=call&&call.sc?TONES[call.sc.id]:'t-blue';
  const name=who==='agent'?`${esc(INFO.agent)} · AI receptionist`:esc(call&&call.caller||'Caller');
  const av=who==='agent'?`<div class="av">${ic('headset')}</div>`:`<div class="av ${tone}">${esc(initials(call&&call.caller))}</div>`;
  d.innerHTML=`${av}<div class="bub"><div class="who">${name}<span class="eq"><i></i><i></i><i></i><i></i></span></div><div class="tx"></div></div>`;
  c.appendChild(d);scrollChat();return d;
}
function setText(b,text){b.querySelector('.tx').textContent=text;scrollChat()}

/* ---------- speech out: words appear as they are spoken ---------- */
const SENT=/(?<=[.!?])\s+(?=[A-Z0-9"'])/;
function chunks(t){const p=t.trim().split(SENT).filter(Boolean);return p.length>1?[p[0],p.slice(1).join(' ')]:p}
const splitW=t=>t.split(/\s+/).filter(Boolean);
const weight=w=>w.length+1+(/[,;:]$/.test(w)?3:0)+(/[.!?]$/.test(w)?6:0);
function starts(ws){const wt=ws.map(weight),tot=wt.reduce((a,b)=>a+b,0)||1;let c=0;return wt.map(x=>{const s=c/tot;c+=x;return s})}
let SPK=null;
function stopSpeech(){if(SPK)SPK.stop();try{speechSynthesis.cancel()}catch(e){}}
let VOICES=[];
function loadVoices(){VOICES=(speechSynthesis.getVoices()||[]).filter(v=>/^en/i.test(v.lang))}
if('speechSynthesis' in window){loadVoices();speechSynthesis.onvoiceschanged=loadVoices}
function pickVoice(prefs){for(const p of prefs||[]){const v=VOICES.find(v=>v.name.startsWith(p));if(v)return v}return null}
const AGENT_BROWSER_VOICE=['Samantha','Google US English','Microsoft Aria','Microsoft Jenny','Karen'];

async function say(b,text,who,sc){
  const tx=b.querySelector('.tx');tx.innerHTML='';
  const ws=splitW(text).map(w=>{const s=document.createElement('span');s.className='w';s.textContent=w+' ';tx.appendChild(s);return s});
  let shown=0;const show=n=>{n=Math.min(n,ws.length);if(n<=shown)return;while(shown<n)ws[shown++].classList.add('on');scrollChat()};
  const ctl={stopped:false,audio:null,wake:null,stop(){this.stopped=true;if(this.audio)this.audio.pause();if(this.wake)this.wake()}};
  stopSpeech();SPK=ctl;b.classList.add('speaking');
  const timed=async(words,base,msPerUnit)=>{const st=starts(words),tot=words.reduce((a,w)=>a+weight(w),0);const T=tot*msPerUnit,t0=performance.now();
    while(!ctl.stopped){const p=(performance.now()-t0)/T;let n=0;while(n<st.length&&st[n]<=p)n++;show(base+n);if(p>=1)break;await new Promise(r=>{ctl.wake=r;setTimeout(r,40)})}};
  try{
    if(!sound){await timed(splitW(text),0,48)}
    else if(INFO.tts){
      const voice=who==='agent'?INFO.agent_voice:sc.tts;const cs=chunks(text);
      const get=c=>fetch(`/api/tts?v=${voice}&t=${encodeURIComponent(c)}`).then(r=>{if(!r.ok)throw new Error('tts');return r.blob()}).then(x=>URL.createObjectURL(x));
      let next=get(cs[0]),base=0;
      for(let i=0;i<cs.length&&!ctl.stopped;i++){
        const cw=splitW(cs[i]),st=starts(cw);let url=null;
        try{url=await next}catch(e){}
        if(i+1<cs.length)next=get(cs[i+1]);
        if(ctl.stopped)break;
        if(!url){await timed(cw,base,48);base+=cw.length;continue}
        await new Promise(res=>{const a=new Audio(url);ctl.audio=a;ctl.wake=res;let raf=0;
          const loop=()=>{if(a.duration&&isFinite(a.duration)){const p=a.currentTime/a.duration;let n=0;while(n<st.length&&st[n]<=p+0.015)n++;show(base+n)}raf=requestAnimationFrame(loop)};
          a.onended=a.onerror=()=>{cancelAnimationFrame(raf);res()};
          a.play().then(loop).catch(async()=>{await timed(cw,base,48);res()})});
        URL.revokeObjectURL(url);base+=cw.length;show(base);
      }
    }
    else if('speechSynthesis' in window){
      await new Promise(res=>{
        const u=new SpeechSynthesisUtterance(text);const v=pickVoice(who==='agent'?AGENT_BROWSER_VOICE:sc.voice);
        if(v)u.voice=v;u.rate=1.0;u.pitch=who==='agent'?1.0:(sc.pitch||1);
        const offs=[];text.replace(/\S+/g,(m,o)=>offs.push(o));let gotB=false;
        u.onboundary=e=>{if(e.name&&e.name!=='word')return;gotB=true;let n=0;while(n<offs.length&&offs[n]<=e.charIndex)n++;show(n)};
        let fin=false;const done=()=>{if(!fin){fin=true;res()}};ctl.wake=done;u.onend=done;u.onerror=done;
        setTimeout(()=>{if(!gotB&&!fin)timed(splitW(text),0,62)},800);
        setTimeout(done,text.length*120+3000);speechSynthesis.speak(u)});
    }
    else{await timed(splitW(text),0,48)}
  }finally{show(ws.length);b.classList.remove('speaking');if(SPK===ctl)SPK=null}
}

/* ---------- pipeline ---------- */
const STAGES=[['listen','audio-lines','Listen','t-blue'],['understand','lightbulb','Understand','t-violet'],['lookup','file-search','Look up','t-teal'],['act','zap','Act','t-amber'],['reply','shield-check','Check & reply','t-green']];
function drawPipe(){
  $('#pipe').innerHTML=STAGES.map(([k,i,t,tone])=>`<div class="st ${tone}" id="st-${k}" data-tone="${tone}"><div class="ic">${ic(i)}</div><div><div class="t">${t}<span id="tg-${k}"></span></div><div class="d" id="d-${k}">Waiting</div></div></div>`).join('');
}
function stage(k,state,text,tag){
  const el=$('#st-'+k);el.className='st '+el.dataset.tone+' '+(state||'');
  if(text!==undefined)$('#d-'+k).innerHTML=text;
  if(tag!==undefined||state==='hot')$('#tg-'+k).innerHTML=tag||'';
}
function resetPipe(){STAGES.forEach(([k])=>stage(k,'','Waiting',''))}
function marked(text,words){let h=esc(text);(words||[]).forEach(w=>{h=h.replace(new RegExp('\\b('+w.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')+')\\b','i'),'<mark>$1</mark>')});return h}

/* ---------- call lifecycle ---------- */
function setStatus(live,txt){$('#dot').className='dot'+(live?' live':'');$('#statusTxt').textContent=txt}
function facts(s){s=s||{};$('#fName').textContent=s.name||call?.caller||'—';$('#fWhen').textContent=[s.day,s.time].filter(Boolean).join(' · ')||'—';$('#fPhone').textContent=s.phone||'—'}
async function startCall(sc){
  if(call&&!call.ended)await hangUp(true);
  const my=++runId;
  stopSpeech();
  $('#chat').innerHTML='';$('#outcome').className='outcome';resetPipe();$('#lat').textContent='';
  document.querySelectorAll('.sc').forEach(b=>b.classList.toggle('running',b.dataset.id===(sc?sc.id:'me')));
  const r=await api('/api/start',{scenario:sc?sc.id:null,brain});
  call={id:r.session,sc,caller:sc?sc.caller:'You',start:Date.now(),ended:false,brain:r.brain};
  $('#fIntent').textContent='—';facts({});
  setStatus(true,sc?`On a call with ${sc.caller}`:'On a call with you');
  $('#hang').disabled=false;
  clearInterval(tick);tick=setInterval(()=>{const s=Math.floor((Date.now()-call.start)/1000);$('#timer').textContent=`${Math.floor(s/60)}:${String(s%60).padStart(2,'0')}`},500);
  sysMsg(`${ic('phone-incoming')}Call connected · brain: ${r.brain==='llm'?'local AI ('+esc(r.model)+')':'scripted'}`);
  stage('reply','hot','Greeting the caller');
  busy=true;
  await say(bubble('agent'),r.greeting,'agent');
  if(my!==runId)return;
  stage('reply','done','Greeted the caller');
  busy=false;
  if(sc){runScenario(sc,my)}
  else{$('#inputbar').style.display='flex';$('#hint').textContent=REC?'Hold the button (or the space bar) and speak, or type below.':'Your browser has no speech input here: type what the caller says.';$('#txt').focus()}
}
async function runScenario(sc,my){
  $('#inputbar').style.display='none';$('#hint').textContent='Dummy caller: the caller\'s lines are fixed, the agent\'s replies are live.';
  for(const line of sc.lines){
    if(my!==runId||!call||call.ended)return;
    await sleep(450);
    stage('listen','hot','Caller is speaking…','');['understand','lookup','act','reply'].forEach(k=>stage(k,'','Waiting',''));
    await say(bubble('caller'),line,'caller',sc);
    if(my!==runId||!call||call.ended)return;
    await turn(line,my);
  }
  if(my===runId&&call&&!call.ended)await hangUp();
}
async function turn(text,my){
  busy=true;
  stage('listen','done',`Heard: “${esc(text.length>90?text.slice(0,88)+'…':text)}”`);
  stage('understand','hot','Working out what the caller wants…');['lookup','act','reply'].forEach(k=>stage(k,'','Waiting',''));
  const b=bubble('agent');b.querySelector('.tx').innerHTML='<span class="typing"><i></i><i></i><i></i></span>';
  const r=await api('/api/turn',{session:call.id,text});
  if(my!==undefined&&my!==runId)return;
  if(r.error){b.remove();sysMsg(ic('triangle-alert')+esc(r.error),'bad');busy=false;return}
  $('#lat').textContent=`${r.brain==='llm'?'local AI':'scripted'} · ${r.latency_ms} ms`;
  if(r.note)sysMsg(ic('triangle-alert')+esc(r.note),'bad');
  const L=r.lookup||{matched:[]};
  stage('listen','done',`Heard: “${marked(text.length>90?text.slice(0,88)+'…':text,L.matched)}”`);
  const conf=Math.round((r.confidence||0)*100);
  stage('understand','done',esc(r.intent_label)+`<span class="muted"> · worked out by ${r.by==='ai'?'the local AI':'the rules'}</span>`,`<span class="tag ${r.intent==='unclear'?'a':'v'}">${conf}% sure</span>`);
  if(!['goodbye','unclear'].includes(r.intent)||$('#fIntent').textContent==='—')$('#fIntent').textContent=r.intent_label;facts(r.slots);
  await sleep(150);
  stage('lookup','hot',`Checking the ${L.searched||INFO.kb.length} knowledge-base entries…`);await sleep(220);
  if(r.kb){
    const m=L.matched&&L.matched.length?`Matched ${L.matched.map(w=>`<mark>${esc(w)}</mark>`).join(' ')} → `:'';
    stage('lookup','done',`<div class="lk">${m}found <b>${esc(r.kb.title)}</b></div><div class="lkq"><small>The fact it may use</small>${esc(r.kb.text)}</div>${L.matched&&L.matched.length?'':`<div class="lkw">${esc(L.why)}</div>`}`,`<span class="tag t">searched ${L.searched} entries</span>`);
  }else stage('lookup','done',esc(L.why||'Nothing to look up'),r.intent==='unclear'?`<span class="tag a">no match</span>`:'');
  await sleep(150);
  stage('act','hot','Deciding…');await sleep(120);
  if(r.action){stage('act','done',esc(r.action.text),`<span class="tag g">${esc(r.action.ref)}</span>`);
    sysMsg(ic(r.action.icon)+esc(r.action.text)+` · <span class="mono">${esc(r.action.ref)}</span>`,'good')}
  else stage('act','done','No action needed');
  await sleep(120);
  stage('reply',r.guard.ok?'hot':'bad',esc(r.guard.text)+(r.worded?'<span class="muted"> · worded by the local AI, facts checked</span>':''),r.guard.ok?'<span class="tag g">passed</span>':'<span class="tag r">blocked</span>');
  if(!r.guard.ok)sysMsg(ic('lock')+esc(r.guard.text),'bad');
  if(r.action)chatEl().appendChild(b);
  await say(b,r.reply,'agent');
  if(my!==undefined&&my!==runId)return;
  stage('reply',r.guard.ok?'done':'bad');
  busy=false;
  if(r.ended){call.ended=true;showOutcome(r.record);endUi()}
}
async function hangUp(silent){
  if(!call||call.ended)return;
  runId++;stopSpeech();call.ended=true;
  const rec=await api('/api/end',{session:call.id});
  if(!silent){sysMsg(ic('phone-off')+'Call ended');showOutcome(rec)}
  endUi();
}
function endUi(){
  clearInterval(tick);setStatus(false,'Call ended');$('#hang').disabled=true;$('#inputbar').style.display='none';
  $('#hint').textContent='';document.querySelectorAll('.sc').forEach(b=>b.classList.remove('running'));busy=false;refresh();
}
const OUT_ICON={'Booked':'calendar-check','Answered':'circle-check-big','Callback':'phone-forwarded','Sent to a person':'user-check','Hung up':'phone-off'};
const OUT_TEXT={'Booked':'Appointment booked, no person needed','Answered':'Question answered, no person needed','Callback':'Callback arranged with a licensed advisor','Sent to a person':'Handed to a person, with a summary so the caller doesn\'t repeat themselves','Hung up':'Caller hung up'};
function showOutcome(rec){
  if(!rec||!rec.outcome)return;
  const o=$('#outcome');const k={'Booked':'Booked','Answered':'Answered','Callback':'Callback','Sent to a person':'person','Hung up':'Hung'}[rec.outcome]||'Hung';
  o.className='outcome show '+k;
  o.innerHTML=`${ic(OUT_ICON[rec.outcome])}<div>Outcome: ${esc(rec.outcome)}<div style="font-weight:400;font-size:12.5px">${esc(OUT_TEXT[rec.outcome])} · ${rec.turns} caller turns · ${rec.seconds}s</div></div>`;
}

/* ---------- mic: the caller's words appear as they are recognised ---------- */
const SR=window.SpeechRecognition||window.webkitSpeechRecognition;
let REC=null,listening=false,heard='',LIVE=null;
if(SR){REC=new SR();REC.lang='en-US';REC.interimResults=true;REC.continuous=true;
  REC.onresult=e=>{let fin='',int='';for(const r of e.results){if(r.isFinal)fin+=r[0].transcript+' ';else int+=r[0].transcript}
    if(!listening&&!LIVE)return;
    heard=(fin+int).replace(/\s+/g,' ').trim();if(!heard)return;
    if(!LIVE){LIVE=bubble('caller');LIVE.classList.add('listening')}
    LIVE.querySelector('.tx').innerHTML=esc(fin)+`<span class="interim">${esc(int)}</span>`;scrollChat();
    stage('listen','hot','Listening… '+`<span class="muted">${esc(heard.split(' ').slice(-6).join(' '))}</span>`)};
  REC.onend=()=>{if(listening){listening=false;micUi()}};
}
function micUi(){$('#mic').classList.toggle('on',listening);$('#mic').innerHTML=ic(listening?'mic-off':'mic')+(listening?'Listening… release to send':'Hold to talk')}
function micDown(){if(!REC||busy||!call||call.ended||listening)return;stopSpeech();heard='';LIVE=null;listening=true;micUi();stage('listen','hot','Listening…','');try{REC.start()}catch(e){}}
function micUp(){if(!listening)return;listening=false;micUi();try{REC.stop()}catch(e){}
  setTimeout(()=>{const t=heard.trim(),b=LIVE;LIVE=null;
    if(!t){if(b)b.remove();stage('listen','','Didn\'t hear anything. Hold the button while you speak.');return}
    b.classList.remove('listening');setText(b,t);turn(t)},600)}
$('#mic').addEventListener('mousedown',micDown);$('#mic').addEventListener('touchstart',e=>{e.preventDefault();micDown()});
window.addEventListener('mouseup',micUp);window.addEventListener('touchend',micUp);
window.addEventListener('keydown',e=>{if(e.code==='Space'&&document.activeElement!==$('#txt')&&call&&!call.ended&&!call.sc&&!document.querySelector('.ov.show')){e.preventDefault();if(!e.repeat)micDown()}});
window.addEventListener('keyup',e=>{if(e.code==='Space'&&listening)micUp()});
async function sendTyped(){const t=$('#txt').value.trim();if(!t||busy||!call||call.ended)return;$('#txt').value='';setText(bubble('caller'),t);await turn(t)}
$('#txt').addEventListener('keydown',e=>{if(e.key==='Enter')sendTyped()});$('#send').onclick=sendTyped;
$('#hang').onclick=()=>hangUp();

/* ---------- header ---------- */
function brainUi(){$('#bLLM').classList.toggle('on',brain==='llm');$('#bScr').classList.toggle('on',brain!=='llm');
  const p=$('#brainPill');
  if(brain==='llm'&&INFO.llm){p.className='pill ok';p.innerHTML=ic('sparkles')+'Local AI: '+esc(INFO.model)}
  else if(brain==='llm'){p.className='pill warn';p.innerHTML=ic('triangle-alert')+'Local AI not running: scripted';p.title='Start Ollama and pull '+INFO.model}
  else{p.className='pill';p.innerHTML=ic('file-cog')+'Scripted brain'}}
$('#bLLM').onclick=()=>{brain='llm';brainUi()};$('#bScr').onclick=()=>{brain='scripted';brainUi()};
function soundUi(){$('#sound').innerHTML=ic(sound?'volume-2':'volume-x')+(sound?'Sound on':'Sound off');$('#sound').title=INFO&&INFO.tts?'Voice: Kokoro, running on this laptop':'Voice: the browser\'s built-in speech'}
$('#sound').onclick=()=>{sound=!sound;if(!sound)stopSpeech();soundUi()};
function openOv(id){$(id).classList.add('show');if(id==='#howOv')showSlide(0)}
document.querySelectorAll('.ov').forEach(o=>o.addEventListener('click',e=>{if(e.target===o||e.target.closest('[data-close]'))o.classList.remove('show')}));
$('#howBtn').onclick=()=>openOv('#howOv');$('#kbBtn').onclick=()=>openOv('#kbOv');
document.querySelectorAll('[data-tab]').forEach(b=>b.onclick=()=>{document.querySelectorAll('[data-tab]').forEach(x=>x.classList.toggle('on',x===b));
  ['K','R','C'].forEach(t=>$('#tab'+t).style.display=(b.dataset.tab.toUpperCase()===t)?(t==='C'?'block':'grid'):'none')});
$('#reset').onclick=async()=>{await api('/api/reset',{});refresh()};

/* ---------- how it works: slides ---------- */
let slide=0;const slides=[...document.querySelectorAll('#howOv .slide')];
function showSlide(i){slide=Math.max(0,Math.min(slides.length-1,i));slides.forEach((s,j)=>s.classList.toggle('on',j===slide));
  $('#howDots').innerHTML=slides.map((_,j)=>`<button class="${j<=slide?'on':''}" data-j="${j}" aria-label="step ${j+1}"></button>`).join('');
  $('#howDots').querySelectorAll('button').forEach(b=>b.onclick=()=>showSlide(+b.dataset.j));
  $('#howCnt').textContent=`${slide+1} of ${slides.length}`;$('#howPrev').disabled=slide===0;
  $('#howNext').innerHTML=slide===slides.length-1?ic('phone-incoming')+'Start a call':'Next'+ic('chevron-right')}
$('#howNext').onclick=()=>{if(slide===slides.length-1)$('#howOv').classList.remove('show');else showSlide(slide+1)};
$('#howPrev').onclick=()=>showSlide(slide-1);
window.addEventListener('keydown',e=>{
  if(e.key==='Escape')document.querySelectorAll('.ov').forEach(o=>o.classList.remove('show'));
  if(!$('#howOv').classList.contains('show'))return;
  if(e.key==='ArrowRight')$('#howNext').click();if(e.key==='ArrowLeft')showSlide(slide-1)});

/* ---------- log ---------- */
async function refresh(){
  const o=await api('/api/overview');const s=o.stats;
  const T=[['Calls','phone',s.calls],['Booked','calendar-check',s.booked],['Answered','circle-check-big',s.answered],['Callbacks','phone-forwarded',s.callback],['Sent to a person','user-check',s.person]];
  $('#tiles').innerHTML=T.map(([l,i,v])=>`<div class="tile"><div class="l">${ic(i)}${l}</div><div class="v">${v}</div></div>`).join('');
  const cls={'Booked':'g','Answered':'g','Callback':'b','Sent to a person':'a','Hung up':''};
  $('#log').innerHTML=o.calls.length?o.calls.map((c,i)=>`<tr class="click" data-i="${i}"><td class="mono">${esc(c.at)}</td><td>${esc(c.caller)}</td><td>${esc(c.intent)}</td><td><span class="tag ${cls[c.outcome]||''}">${esc(c.outcome)}</span></td><td>${c.turns}</td><td class="muted">${c.brain==='llm'?'local AI':'scripted'}${c.guard_blocks?` · <span class="tag r">${c.guard_blocks} blocked</span>`:''}</td></tr>`).join(''):'<tr><td colspan="6" class="muted">No calls yet.</td></tr>';
  $('#log').querySelectorAll('tr.click').forEach(tr=>tr.onclick=()=>showRec(o.calls[+tr.dataset.i]));
  const R=[...o.bookings.map(b=>({ref:b.ref,t:`${ic('calendar-check')}<b>${esc(b.name)}</b>: ${esc(b.topic)}, ${esc(b.day)} ${esc(b.time)}`})),
           ...o.callbacks.map(c=>({ref:c.ref,t:`${ic('phone-forwarded')}<b>${esc(c.name)}</b>: call back on ${esc(c.phone)} (${esc(c.reason)})`})),
           ...o.transfers.map(t=>({ref:t.ref,t:`${ic('user-check')}<b>${esc(t.caller)}</b>: ${esc(t.reason)}. Note for the team: “${esc(t.summary)}”`}))];
  $('#records').innerHTML=`<div style="font-size:12px;font-weight:650;color:var(--mute);text-transform:uppercase;letter-spacing:.06em;margin-bottom:4px">What the actions created</div>`+
    (R.length?R.map(r=>`<div class="rec"><span class="mono tag">${esc(r.ref)}</span><div>${r.t}</div></div>`).join(''):'<div class="muted" style="font-size:12.5px;padding:6px 0">Bookings, callback tickets and hand-offs appear here.</div>');
}
function showRec(c){
  const tone=TONES[c.scenario]||'t-blue';
  $('#recBody').innerHTML=`<h3>Call with ${esc(c.caller)}</h3><div class="muted">${esc(c.at)} · ${esc(c.intent)} · outcome: <b>${esc(c.outcome)}</b> · ${c.turns} caller turns · ${c.seconds}s · ${c.brain==='llm'?'local AI':'scripted'}${c.refs.length?' · '+c.refs.map(esc).join(', '):''}</div>
  <div style="margin-top:14px;display:flex;flex-direction:column;gap:10px">${c.transcript.map(t=>t.who==='agent'
    ?`<div class="msg agent"><div class="av">${ic('headset')}</div><div class="bub"><div class="who">${esc(INFO.agent)}</div>${esc(t.text)}</div></div>`
    :`<div class="msg caller"><div class="av ${tone}">${esc(initials(c.caller))}</div><div class="bub"><div class="who">${esc(c.caller)}</div>${esc(t.text)}</div></div>`).join('')}</div>`;
  openOv('#recOv');
}

/* ---------- boot ---------- */
(async()=>{
  INFO=await api('/api/info');
  if(!INFO.llm)brain='scripted';
  drawPipe();brainUi();soundUi();
  $('#howKbN').textContent=INFO.kb.length;
  if(!INFO.tts)$('#howVoice').textContent='The browser\'s built-in voices (Kokoro, an open-source voice model, when installed)';
  const me=`<button class="sc me" data-id="me"><div class="si">${ic('mic')}</div><b>Talk to it yourself</b><span>Use your microphone, or type</span><span class="exp">Live</span></button>`;
  $('#start').innerHTML=me+INFO.scenarios.map(s=>`<button class="sc" data-id="${s.id}"><div class="si ${TONES[s.id]}">${ic(s.icon==='calendar-clock'?'calendar-check':s.icon)}</div><b>${esc(s.caller)}</b><span>${esc(s.title)}</span><span class="exp">Expected: ${esc(s.expect)}</span></button>`).join('');
  $('#start').querySelectorAll('.sc').forEach(b=>b.onclick=()=>startCall(b.dataset.id==='me'?null:INFO.scenarios.find(s=>s.id===b.dataset.id)));
  $('#tabK').innerHTML=INFO.kb.map(e=>`<div class="kbe"><b>${esc(e.title)}</b>${esc(e.text)}<div class="kw">Trigger words: ${e.keywords.slice(0,7).map(esc).join(', ')}</div></div>`).join('');
  $('#tabR').innerHTML=INFO.rules.map(r=>`<div class="rule"><div class="ic">${ic(r.icon)}</div><div><b>${esc(r.title)}</b><div class="muted">${esc(r.text)}</div></div></div>`).join('');
  $('#tabC').innerHTML=INFO.scenarios.map(s=>`<div class="kbe" style="margin-top:10px"><b>${esc(s.caller)}: ${esc(s.title)}</b><ol style="margin:6px 0 0;padding-left:18px">${s.lines.map(l=>`<li>${esc(l)}</li>`).join('')}</ol><div class="kw">Expected outcome: ${esc(s.expect)}</div></div>`).join('');
  refresh();
  // deep links: #how, #kb, #play=<caller id>, #mute, #scripted, #slide=<n> (combine with &)
  const H=new URLSearchParams(location.hash.slice(1));
  if(H.has('mute')){sound=false;soundUi()}
  if(H.has('scripted')){brain='scripted';brainUi()}
  if(H.has('how')){openOv('#howOv');if(H.get('slide'))showSlide(+H.get('slide')-1)}
  if(H.has('kb'))openOv('#kbOv');
  if(H.get('play')){const sc=INFO.scenarios.find(s=>s.id===H.get('play'));if(sc)startCall(sc)}
})();
</script></body></html>
"""

if __name__ == "__main__":
    main()
