"""سيرفر "صحتك": يعرض الصفحة، ويدير المواعيد، ويشغّل الشات بوت.

التشغيل:
    pip install -r requirements.txt
    python main.py
ثم افتح http://127.0.0.1:8000
"""
import json
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

import admin_api
import ai
import db

BASE = Path(__file__).parent
DATA_FILE = BASE / "clinic_data.json"


def load_env():
    env = BASE / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


load_env()
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
LLM_MODEL = os.getenv("LLM_MODEL", "gemini-3.8-flash")

TZ = ZoneInfo("Africa/Cairo")
DAYS = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]
DAYS_AHEAD = 14
PAYMENT_METHODS = [
    ("كاش في العيادة", "cash"),
    ("بطاقة بنكية", "card"),
    ("محفظة إلكترونية", "wallet"),
    ("تحويل بنكي", "bank"),
    ("تأمين صحي", "insurance"),
]


def now() -> datetime:
    return datetime.now(TZ).replace(tzinfo=None)


def load_data() -> dict:
    return json.loads(DATA_FILE.read_text(encoding="utf-8"))


to24 = db.to24


def display_time(value: str) -> str:
    """الصفحة بتعرض المواعيد بصيغة "10:30 AM"."""
    return datetime.strptime(to24(value), "%H:%M").strftime("%I:%M %p")


def to12(value: str) -> str:
    t = datetime.strptime(value, "%H:%M")
    return f"{t.hour % 12 or 12}:{t:%M} {'ص' if t.hour < 12 else 'م'}"


def free_slots(doctor: dict, clinic: dict, taken: set) -> list:
    """المواعيد الفاضية للدكتور خلال الأيام الجاية (المحجوز واللي فات بيتشال)."""
    explicit = {}
    for s in doctor.get("available_slots", []):
        times = explicit.setdefault(s["date"], [])
        if s["status"] == "available":
            times.append(to24(s["time"]))

    current, slots = now(), []
    for offset in range(DAYS_AHEAD):
        day = current.date() + timedelta(days=offset)
        day_name, date = DAYS[day.weekday()], day.isoformat()
        if day_name in clinic.get("closed_days", []):
            continue
        times = explicit.get(date, [to24(t) for t in doctor.get("daily_times", [])])
        for time in sorted(times):
            if datetime.fromisoformat(f"{date}T{time}") <= current or (doctor["id"], date, time) in taken:
                continue
            slots.append({
                "slot_id": f"{doctor['id']}|{date}|{time}",
                "day": day_name,
                "date": date,
                "time": time,
            })
    return slots


def build_context() -> dict:
    clinic, taken = db.clinic_info(), db.taken_slots()
    doctors = [
        {**d, "available_slots": free_slots(d, clinic, taken)}
        for d in db.all_doctors()
    ]
    return {"clinic_info": clinic, "doctors_with_available_slots": doctors}


# ───────────────────────── فهم العربي ─────────────────────────

def normalize_ar(text: str) -> str:
    text = re.sub(r"[ً-ْـ]", "", (text or "").lower())
    for src, dst in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ة", "ه"), ("ى", "ي")):
        text = text.replace(src, dst)
    return text.strip()


def tokenize(text: str) -> list:
    words = []
    for w in re.findall(r"[\w؀-ۿ]+", normalize_ar(text)):
        w = re.sub(r"^(وبال|وال|بال|فال|لل|ال)(?=\w{2,})", "", w)
        words.append(w)
    return words


# التخصص ← كلمات وأعراض بتدل عليه. المطابقة من أول الكلمة، والعبارات تطابق كنص.
# الترتيب مهم: "ابني عنده سخونية" يروح للأطفال قبل الباطنة.
SPECIALTY_HINTS = {
    "الأطفال": ["اطفال", "طفل", "ابني", "بنتي", "رضيع", "بيبي", "pediatr"],
    "النساء والتوليد": ["نسا", "توليد", "حمل", "حامل", "ولاده", "دوره الشهريه", "gyn"],
    "الأسنان": ["اسنان", "سناني", "سنان", "ضرس", "ضروس", "لثه", "تقويم", "dent"],
    "العيون": ["عيون", "عيني", "عينيا", "نظر", "نضاره", "رمد", "ophthal"],
    "الأنف والأذن والحنجرة": ["اذن", "ودني", "ودن", "زور", "حلق", "لوز", "جيوب", "انف", "مناخير", "حنجره", "ent"],
    "القلب": ["قلب", "ضغط", "خفقان", "cardio"],
    "الجلدية": ["جلد", "حبوب", "اكزيما", "حساسيه في جسمي", "هرش", "شعري", "تساقط", "derma"],
    "العظام": ["عظام", "عضم", "مفصل", "مفاصل", "ركبه", "ركبتي", "ظهري", "كسر", "رقبتي", "كتفي", "ortho"],
    "المخ والأعصاب": ["مخ", "اعصاب", "صداع", "دماغ", "راسي", "دوخه", "تنميل", "neuro"],
    "المسالك البولية": ["مسالك", "بول", "كلي", "كليه", "حصوه", "urolog"],
    "التغذية العلاجية": ["تغذيه", "رجيم", "دايت", "تخسيس", "وزني", "nutrition"],
    "الصدر والجهاز التنفسي": ["صدر", "كحه", "ربو", "تنفس", "pulmo"],
    "النفسية والعصبية": ["نفسيه", "نفساني", "اكتئاب", "قلق", "توتر", "ارق", "psych"],
    "الجراحة العامة": ["جراحه", "جراح", "فتق", "زايده", "مراره", "surg"],
    "العلاج الطبيعي": ["علاج طبيعي", "تاهيل", "physio"],
    "الباطنة": ["باطنه", "بطن", "معده", "مغص", "اسهال", "قولون", "سكر", "سخونيه", "حراره", "برد", "انفلونزا", "internal"],
}
# كلمات قصيرة لازم تطابق الكلمة كلها
EXACT_HINTS = {"ent", "انف", "مخ", "كلي", "بول", "حمل", "سنان", "برد"}

EMERGENCY = [
    r"(الم|وجع|ضغط|نغزه)\s*(شديد\s*)?(في|ف)\s*(صدري|الصدر|قلبي)", r"(صدري|قلبي)\s*(بيوجعني|واجعني)",
    r"مش (قادر|قادره|عارف|عارفه) (اتنفس|ياخد نفسه|اخد نفسي)", r"ضيق (شديد )?(في )?(ال)?(تنفس|نفس)",
    r"نزيف", r"اغم[يى]|فقد(ت)? الوعي|مغمي علي", r"جلطه", r"تشنج", r"تسمم", r"حادثه",
    r"chest pain|can'?t breathe|bleeding|unconscious",
]
CRISIS = [r"انتحر|انتحار", r"(عايز|عاوز|نفسي)[ةه]? ?(اموت|انهي حياتي)", r"(ااذي|اذي|اموت) نفسي", r"suicid|kill myself"]


def safety_reply(message: str):
    norm = normalize_ar(message)
    if any(re.search(p, norm) for p in CRISIS):
        reply = ("أنا آسف إنك حاسس كده، وإنت مش لوحدك. لو في خطر عليك دلوقتي اتصل بالإسعاف 123 فوراً.\n"
                 "وتقدر تكلم الخط الساخن للصحة النفسية 16328. وحاول تخلي حد بتثق فيه جنبك دلوقتي وتقوله إنت حاسس بإيه.")
    elif any(re.search(p, norm) for p in EMERGENCY):
        reply = ("⚠️ اللي بتوصفه ممكن يكون حالة طارئة. اتصل بالإسعاف 123 أو روح أقرب طوارئ دلوقتي، "
                 "ومتستناش ميعاد كشف.")
    else:
        return None
    return {"reply": reply, "intent": "emergency", "suggested_slots": [], "actions": []}


def detect_specialty(message: str):
    norm, words = normalize_ar(message), tokenize(message)
    for specialty, hints in SPECIALTY_HINTS.items():
        for hint in hints:
            if " " in hint:
                if hint in norm:
                    return specialty
            elif any(w == hint if hint in EXACT_HINTS else w.startswith(hint) for w in words):
                return specialty
    return None


def detect_doctors(message: str, doctors: list) -> list:
    words = set(tokenize(message))
    has_cue = bool(words & {"دكتور", "دكتوره", "د", "مع", "dr"})
    scored = []
    for d in doctors:
        name = set(tokenize(d["name"]) + tokenize(d.get("name_en", ""))) - {"د", "dr", "عبد", "el", "abd"}
        score = len(words & name)
        if score >= 2 or (score == 1 and has_cue):
            scored.append((score, d))
    best = max((s for s, _ in scored), default=0)
    return [d for s, d in scored if s == best]


def detect_date(message: str):
    norm = normalize_ar(message)
    today = now().date()
    if re.search(r"بعد بكر[هاة]", norm):
        return (today + timedelta(days=2)).isoformat()
    if re.search(r"بكر[هاة]|غدا|tomorrow", norm):
        return (today + timedelta(days=1)).isoformat()
    if re.search(r"النهارده|انهارده|اليوم|today", norm):
        return today.isoformat()
    words = tokenize(message)
    for index, name in enumerate(DAYS):
        short = tokenize(name)[0]
        # "احد" لوحدها معناها "أي حد"، فنقبل "الأحد" بس
        if (short == "احد" and "الاحد" in norm) or (short != "احد" and short in words):
            return (today + timedelta(days=(index - today.weekday()) % 7)).isoformat()
    return None


def make_slot(doctor: dict, slot: dict) -> dict:
    return {
        **slot,
        "doctor_id": doctor["id"],
        "provider_name": doctor["name"],
        "specialty": doctor["specialty"],
        "location": doctor["location"],
        "fee": doctor["fee"],
    }


def book_actions(slots: list) -> list:
    return [
        {
            "label": f"حجز {s['provider_name']} ({s['day']} {to12(s['time'])})",
            "action_type": "book_slot",
            "payload": s,
        }
        for s in slots[:4]
    ]


def payment_actions() -> list:
    return [
        {"label": label, "action_type": "select_payment", "payload": {"payment_method": code}}
        for label, code in PAYMENT_METHODS
    ]


def filter_action(specialty: str, doctors: list) -> dict:
    english = next((d.get("specialty_en") for d in doctors if d["specialty"] == specialty), specialty)
    return {
        "label": f"عرض دكاترة {specialty} في الصفحة",
        "action_type": "filter_specialty",
        "payload": {"specialty": specialty, "specialty_en": english},
    }


# ───────────────────── الرد من غير نموذج ذكاء اصطناعي ─────────────────────

def fallback_response(message: str, context: dict, history: list = ()) -> dict:
    norm = normalize_ar(message)
    words = tokenize(message)
    clinic_info = context.get("clinic_info", {})
    doctors = context.get("doctors_with_available_slots", [])

    def answer(reply, intent, actions=(), slots=()):
        return {"reply": reply, "intent": intent, "suggested_slots": list(slots), "actions": list(actions)}

    specialty = detect_specialty(message)
    named = detect_doctors(message, doctors)

    # 1. إلغاء أو تعديل
    if re.search(r"الغي|الغاء|الغيها|اعدل|تعديل|اغير (ال)?(حجز|ميعاد|موعد)|cancel", norm):
        return answer(
            f"{clinic_info.get('cancellation_policy', '')}\nالإلغاء من شاشة \"مواعيدي\"، ولتغيير الميعاد الغيه واحجز غيره.",
            "cancel_help",
            [{"label": "افتح مواعيدي", "action_type": "open_my", "payload": {}}],
        )

    # 2. بيانات العيادة والأسئلة الشائعة
    if re.search(r"ورق|اوراق|مستندات", norm):
        faq = next((f for f in clinic_info.get("faqs", []) if "ورا" in normalize_ar(f["question"])), None)
        if faq:
            return answer(faq["answer"], "faq")
    if re.search(r"صيام|اصوم|صايم|تحضير", norm):
        faq = next((f for f in clinic_info.get("faqs", []) if "تحضير" in normalize_ar(f["question"])), None)
        if faq:
            return answer(faq["answer"], "faq")
    if re.search(r"مواعيد (ال)?(عمل|شغل)|شغالين|ساعات العمل|بتفتحوا|عنوان|العياده فين|مكانكم", norm):
        return answer(
            f"{clinic_info.get('name')}\nالعنوان: {clinic_info.get('address')}\nمواعيد العمل: {clinic_info.get('working_hours')}",
            "clinic_info",
        )

    # 3. طرق الدفع
    if any(w.startswith(("دفع", "ادفع", "كاش", "فيزا", "محفظ", "تامين", "pay")) for w in words):
        return answer("طرق الدفع المتاحة: " + "، ".join(l for l, _ in PAYMENT_METHODS) + ".",
                      "payment_options", payment_actions())

    # 4. فهم الطلب، ولو ناقص نرجع لكلام المستخدم اللي قبله
    date = detect_date(message)
    cheapest = bool(re.search(r"ارخص|اقل سعر|رخيص|cheap", norm))
    follow_up = bool(date or cheapest or re.search(r"سعر|بكام|ميعاد|مواعيد|تاني|غيره|احجز|فين|في ", norm))
    if not specialty and not named and follow_up:
        for item in reversed(list(history)):
            if item.get("role") != "user":
                continue
            specialty = detect_specialty(item.get("content", ""))
            named = detect_doctors(item.get("content", ""), doctors)
            if specialty or named:
                break

    places = {part for d in doctors for part in d["location"].split(" - ")}
    area = next((a for a in sorted(places, key=len, reverse=True) if normalize_ar(a) in norm), None)
    matched = named or [d for d in doctors if specialty and d["specialty"] == specialty]
    if not matched and (cheapest or area):
        matched = doctors

    if matched:
        specialty_name = matched[0]["specialty"]
        notes = []
        if area:
            nearby = [d for d in matched if area in d["location"]]
            if nearby:
                matched = nearby
            else:
                notes.append(f"مفيش في {area} للطلب ده، دي أقرب اختيارات متاحة.")

        options = []
        for d in matched:
            free = [s for s in d["available_slots"] if not date or s["date"] == date]
            if free:
                options.append((d, free))
        if not options and date:
            notes.append("مفيش مواعيد في اليوم ده، دي أقرب مواعيد بعده.")
            options = [(d, d["available_slots"]) for d in matched if d["available_slots"]]
        if not options:
            return answer("مفيش مواعيد متاحة حالياً للطلب ده.", "no_slots")

        if cheapest:
            options.sort(key=lambda o: (o[0]["fee"], o[1][0]["date"], o[1][0]["time"]))
        else:
            options.sort(key=lambda o: (o[1][0]["date"], o[1][0]["time"], o[0]["fee"]))
        top = options[:3]

        slots = [make_slot(d, free[0]) for d, free in top]
        lines = [
            f"• {d['name']} ({d['specialty']}) — {d['fee']} ج.م — {d['location']}\n"
            f"  أقرب ميعاد: {free[0]['day']} {free[0]['date']} الساعة {to12(free[0]['time'])}"
            for d, free in top
        ]
        symptom = specialty and not named and normalize_ar(specialty).replace("ال", "", 1) not in norm
        if symptom:
            notes.insert(0, f"حسب كلامك، الأنسب تبدأ بتخصص {specialty} (ده توجيه للحجز مش تشخيص).")
        actions = book_actions(slots)
        if specialty or named:
            actions.append(filter_action(specialty_name, doctors))
        return answer("\n".join(notes + lines), "booking_help", actions, slots)

    specs = "، ".join(sorted({d["specialty"] for d in doctors}))
    return answer(
        f"أهلاً بك! قولي بتشتكي من إيه أو عايز تخصص إيه، وأنا أرشحلك الدكتور والميعاد.\nالتخصصات المتاحة: {specs}.",
        "general_help",
    )


# ───────────────────── الرد بنموذج ذكاء اصطناعي ─────────────────────

def system_prompt(context: dict) -> str:
    clinic = context["clinic_info"]
    week = now().date() + timedelta(days=7)
    free = {
        d["id"]: {(s["date"], s["time"]) for s in d["available_slots"]}
        for d in context["doctors_with_available_slots"]
    }
    dates = sorted({date for slots in free.values() for date, _ in slots if date < week.isoformat()})
    rows = []
    for d in context["doctors_with_available_slots"]:
        usual = sorted(to24(t) for t in d["daily_times"])
        changes = []
        for date in dates:
            times = sorted(t for day, t in free[d["id"]] if day == date)
            if times != usual:
                changes.append(f"{date[5:]}={','.join(times) or 'x'}")
        area = d["location"]
        rows.append(f"{d['id']}|{d['name']}|{d['specialty']}|{d['fee']}|{area}|{','.join(usual)}|{';'.join(changes)}")
    calendar = "، ".join(f"{DAYS[datetime.fromisoformat(x).weekday()]} {x}" for x in dates)

    current = now()
    return f"""أنت مساعد الحجز في تطبيق "صحتك". اتكلم بالمصري البسيط، ولو المستخدم كتب إنجليزي رد إنجليزي.
النهارده {DAYS[current.weekday()]} {current:%Y-%m-%d} والساعة {current:%H:%M} بتوقيت مصر.

فكّر قبل ما ترد:
- افهم المستخدم محتاج إيه من الرسالة ومن الكلام اللي قبلها (تخصص، دكتور، يوم، ميزانية، منطقة).
- لو وصف أعراض، رشّح التخصص المناسب ووضّح باختصار ليه. ممنوع تشخّص أو تقترح أدوية.
- لو الطلب ناقص ومش قادر ترشّح، اسأل سؤال واحد بس.
- لو فيه أعراض خطيرة، قوله يتصل بالإسعاف 123 فوراً.
- استخدم البيانات اللي تحت بس. ممنوع تخترع دكتور أو سعر أو ميعاد.
- إنت مش بتحجز بنفسك: المستخدم بيضغط زرار الحجز ويأكد. ماتقولش إن الحجز تم.
- خلي الرد قصير، ورشّح 3 دكاترة بالكتير.

بيانات العيادة: {json.dumps(clinic, ensure_ascii=False)}
طرق الدفع: {"، ".join(f"{l} ({c})" for l, c in PAYMENT_METHODS)}

الأيام المتاحة للحجز: {calendar}
الدكاترة (id|الاسم|التخصص|الكشف بالجنيه|المدينة - المنطقة|مواعيده اليومية|استثناءات).
الاستثناء "MM-DD=مواعيد" بيلغي مواعيده اليومية في اليوم ده، و x معناها مفيش:
{chr(10).join(rows)}

رد بـ JSON فقط بالشكل ده:
{{"reply": "نص الرد", "slot_ids": ["id|YYYY-MM-DD|HH:MM"], "specialty": null, "show_payment": false, "show_my_appointments": false}}
slot_ids: لحد 4 مواعيد من القائمة بتناسب الطلب، أو فاضية.
specialty: اسم التخصص زي ما هو مكتوب لو الكلام عن تخصص."""


def llm_response(message: str, context: dict, history: list) -> dict:
    messages = [{"role": "system", "content": system_prompt(context)}]
    messages += [
        {"role": h["role"], "content": str(h.get("content", ""))[:1500]}
        for h in history[-8:]
        if h.get("role") in ("user", "assistant")
    ]
    messages.append({"role": "user", "content": message})

    text = ai.ask(LLM_API_KEY, LLM_BASE_URL, LLM_MODEL, messages)
    out = json.loads(re.search(r"\{.*\}", text, re.S).group(0))

    # الأزرار بتتبني من بيانات السيرفر فقط، فأي ميعاد مخترع بيتشال
    doctors = context["doctors_with_available_slots"]
    real = {s["slot_id"]: make_slot(d, s) for d in doctors for s in d["available_slots"]}
    slots = [real[i] for i in out.get("slot_ids") or [] if i in real][:4]
    actions = book_actions(slots)
    if out.get("specialty") in {d["specialty"] for d in doctors}:
        actions.append(filter_action(out["specialty"], doctors))
    if out.get("show_payment"):
        actions += payment_actions()
    if out.get("show_my_appointments"):
        actions.append({"label": "افتح مواعيدي", "action_type": "open_my", "payload": {}})

    return {"reply": str(out["reply"]), "intent": "ai", "suggested_slots": slots, "actions": actions}


# ───────────────────────── الـ API ─────────────────────────

db.init_db(load_data(), os.getenv("ADMIN_USER", "admin"), os.getenv("ADMIN_PASSWORD", "0000"))
app = FastAPI(title="Sehatak")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["null"],  # لو فتحت index.html كملف مباشرة
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Authorization"],
)


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=1000)
    history: list[dict] = []


class SignupIn(BaseModel):
    name: str = Field(min_length=2, max_length=60)
    email: str = Field(max_length=120, pattern=r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
    phone: str = Field(pattern=r"^0?1[0125]\d{8}$")
    password: str = Field(min_length=6, max_length=100)
    lat: float | None = Field(None, ge=-90, le=90)  # موقع المريض وقت التسجيل (اختياري)
    lng: float | None = Field(None, ge=-180, le=180)
    city: int | None = Field(None, ge=0, le=len(admin_api.CITIES) - 1)


class LoginIn(BaseModel):
    login: str = Field(max_length=120)  # إيميل أو رقم موبايل
    password: str = Field(max_length=100)


class BookIn(BaseModel):
    doctor_id: str
    date: str
    time: str
    payment_method: str = Field("", max_length=60)
    facility_ar: str = Field("", max_length=120)
    facility_en: str = Field("", max_length=120)
    city: int = Field(0, ge=0, le=len(admin_api.CITIES) - 1)
    reminder: int = Field(60, ge=0, le=1440)


class CancelIn(BaseModel):
    booking_id: int


class ReminderIn(BaseModel):
    booking_id: int
    reminder: int = Field(ge=0, le=1440)


def clean_phone(phone: str) -> str:
    return "+20" + phone.lstrip("0")


def new_session(con, user) -> dict:
    token = secrets.token_urlsafe(32)
    expires = (now() + timedelta(days=30)).isoformat()
    con.execute("INSERT INTO sessions VALUES (?,?,?)", (db.hash_token(token), user["id"], expires))
    return {"token": token, "name": user["name"], "phone": user["phone"]}


def current_user(authorization: str = Header("")) -> dict:
    token = authorization.removeprefix("Bearer ").strip()
    with db.connect() as con:
        row = con.execute(
            """SELECT u.id, u.name, u.phone FROM sessions s JOIN users u ON u.id = s.user_id
               WHERE s.token_hash = ? AND s.expires_at > ?""",
            (db.hash_token(token), now().isoformat()),
        ).fetchone()
    if not row:
        raise HTTPException(401, "سجّل الدخول من جديد")
    return dict(row)


@app.post("/api/signup")
def api_signup(body: SignupIn):
    try:
        with db.connect() as con:
            cur = con.execute(
                "INSERT INTO users (name, email, phone, password_hash, lat, lng, city) VALUES (?,?,?,?,?,?,?)",
                (body.name.strip(), body.email.lower(), clean_phone(body.phone), db.hash_password(body.password),
                 body.lat, body.lng, admin_api.CITIES[body.city] if body.city is not None else None),
            )
            user = con.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
            return new_session(con, user)
    except sqlite3.IntegrityError:
        raise HTTPException(409, "الإيميل أو رقم الموبايل مسجل قبل كده")


@app.post("/api/login")
def api_login(body: LoginIn):
    login = body.login.strip().lower()
    if re.fullmatch(r"0?1[0125]\d{8}", login):
        login = clean_phone(login)
    with db.connect() as con:
        user = con.execute("SELECT * FROM users WHERE email = ? OR phone = ?", (login, login)).fetchone()
        if not user or not db.check_password(body.password, user["password_hash"]):
            raise HTTPException(401, "بيانات الدخول غير صحيحة")
        return new_session(con, user)


@app.post("/api/logout")
def api_logout(authorization: str = Header("")):
    token = authorization.removeprefix("Bearer ").strip()
    with db.connect() as con:
        con.execute("DELETE FROM sessions WHERE token_hash = ?", (db.hash_token(token),))
    return {"ok": True}


@app.get("/api/me")
def api_me(user: dict = Depends(current_user)):
    with db.connect() as con:
        rows = con.execute(
            """SELECT b.*, d.name, d.name_en, d.specialty, d.specialty_en
               FROM bookings b JOIN doctors d ON d.id = b.doctor_id
               WHERE b.user_id = ? ORDER BY b.date, b.time""",
            (user["id"],),
        ).fetchall()
    return {"name": user["name"], "phone": user["phone"], "appointments": [dict(r) for r in rows]}


@app.get("/")
def home():
    return FileResponse(BASE / "index.html")


@app.get("/api/data")
def api_data():
    context = build_context()
    doctors = [
        {**d, "daily_times": sorted({display_time(t) for t in d["daily_times"]}, key=to24)}
        for d in context["doctors_with_available_slots"]
    ]
    return {"clinic_info": context["clinic_info"], "doctors": doctors}


@app.post("/api/chat")
def api_chat(body: ChatIn):
    urgent = safety_reply(body.message)  # الطوارئ مش بتستنى النموذج
    if urgent:
        return {**urgent, "source": "safety"}
    context = build_context()
    if LLM_API_KEY:
        try:
            return {**llm_response(body.message, context, body.history), "source": "ai"}
        except Exception as error:
            print(f"[chat] تعذر استخدام النموذج، هنستخدم الرد الاحتياطي: {error}")
    result = fallback_response(body.message, context, body.history)
    if LLM_API_KEY:
        result["reply"] = "⚠️ الذكاء الاصطناعي مش متاح دلوقتي، ده رد مبسط:\n" + result["reply"]
    return {**result, "source": "rules"}


@app.post("/api/book")
def api_book(body: BookIn, user: dict = Depends(current_user)):
    context = build_context()
    doctor = next((d for d in context["doctors_with_available_slots"] if d["id"] == body.doctor_id), None)
    if not doctor:
        raise HTTPException(404, "الدكتور غير موجود")
    taken_message = "الميعاد ده مش متاح، اختار ميعاد تاني"
    if not any(s["date"] == body.date and s["time"] == body.time for s in doctor["available_slots"]):
        raise HTTPException(409, taken_message)
    values = {**body.model_dump(), "user_id": user["id"], "price": doctor["fee"]}
    try:
        with db.connect() as con:
            cur = con.execute(
                f"INSERT INTO bookings ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                list(values.values()),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(409, taken_message)
    return {"booking_id": cur.lastrowid}


def own_booking(con, booking_id: int, user: dict):
    row = con.execute(
        "SELECT * FROM bookings WHERE id = ? AND user_id = ? AND status = 'booked'", (booking_id, user["id"])
    ).fetchone()
    if not row:
        raise HTTPException(404, "الحجز غير موجود")
    return row


@app.post("/api/cancel")
def api_cancel(body: CancelIn, user: dict = Depends(current_user)):
    with db.connect() as con:
        booking = own_booking(con, body.booking_id, user)
        start = datetime.fromisoformat(f"{booking['date']}T{booking['time']}")
        hours = db.clinic_info().get("cancel_hours", 4)
        if start - now() < timedelta(hours=hours):
            raise HTTPException(400, f"الإلغاء متاح قبل الميعاد بـ {hours} ساعات على الأقل")
        con.execute("UPDATE bookings SET status = 'cancelled' WHERE id = ?", (body.booking_id,))
    return {"ok": True}


@app.post("/api/reminder")
def api_reminder(body: ReminderIn, user: dict = Depends(current_user)):
    with db.connect() as con:
        own_booking(con, body.booking_id, user)
        con.execute("UPDATE bookings SET reminder = ? WHERE id = ?", (body.reminder, body.booking_id))
    return {"ok": True}


# ───────────────────────── طلب الإسعاف ─────────────────────────

class EmergencyIn(BaseModel):
    name: str = Field(min_length=2, max_length=60)
    phone: str = Field(min_length=7, max_length=20, pattern=r"^[0-9+\-\s()]+$")
    address: str = Field("", max_length=200)
    lat: float | None = Field(None, ge=-90, le=90)
    lng: float | None = Field(None, ge=-180, le=180)
    accuracy: float | None = Field(None, ge=0, le=1_000_000)
    note: str = Field("", max_length=500)


class EmergencyLocIn(BaseModel):
    key: str = Field(min_length=4, max_length=64)
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    accuracy: float | None = Field(None, ge=0, le=1_000_000)


_ER_HITS: dict = {}  # IP ← أوقات آخر طلبات (حماية بسيطة من الإزعاج)
ER_LIMIT, ER_WINDOW = 8, timedelta(minutes=10)


def optional_user(authorization: str = Header("")):
    try:
        return current_user(authorization)
    except HTTPException:
        return None  # الطوارئ مش لازم تسجيل دخول


def serialize_emergency(row, current_ts: str | None = None, include_key: bool = False) -> dict:
    d = dict(row)
    distance_km = None
    eta = d.get("eta_minutes")
    if d.get("lat") is not None and d.get("lng") is not None and d.get("amb_lat") is not None and d.get("amb_lng") is not None:
        distance_km = round(db.haversine_km(d["lat"], d["lng"], d["amb_lat"], d["amb_lng"]), 2)
        if eta is None and d.get("stage") == "en_route":
            eta = db.estimate_eta_minutes(distance_km)
    if d.get("stage") == "arrived":
        eta = 0
    payload = {
        "id": d["id"],
        "status": d["status"],
        "stage": d.get("stage") or ("resolved" if d["status"] == "resolved" else "accepted" if d["status"] == "ack" else "pending"),
        "name": d["name"],
        "phone": d["phone"],
        "address": d["address"],
        "lat": d["lat"],
        "lng": d["lng"],
        "accuracy": d["accuracy"],
        "note": d["note"],
        "created_at": d["created_at"],
        "ack_at": d["ack_at"],
        "resolved_at": d["resolved_at"],
        "amb_lat": d.get("amb_lat"),
        "amb_lng": d.get("amb_lng"),
        "amb_updated_at": d.get("amb_updated_at"),
        "amb_unit": d.get("amb_unit") or "",
        "driver_name": d.get("driver_name") or "",
        "driver_phone": d.get("driver_phone") or "",
        "eta_minutes": eta,
        "distance_km": distance_km,
        "server_now": current_ts or now().isoformat(timespec="seconds"),
    }
    if include_key:
        payload["key"] = d["public_key"]
    return payload


@app.post("/api/emergency")
def api_emergency(body: EmergencyIn, request: Request, user=Depends(optional_user)):
    if (body.lat is None or body.lng is None) and not body.address.strip():
        raise HTTPException(422, "لازم تحدّث موقعك (GPS) أو تكتب العنوان قبل إرسال الطلب")

    current = now()
    ip = request.client.host if request.client else "?"
    hits = [t for t in _ER_HITS.get(ip, []) if current - t < ER_WINDOW]

    phone = body.phone.strip()
    fields = (body.name.strip(), body.address.strip(), body.lat, body.lng, body.accuracy, body.note.strip())
    with db.connect() as con:
        # نفس الرقم وعنده طلب شغال: نحدّث بياناته بدل ما نكرر الإنذار
        same = con.execute(
            "SELECT * FROM emergencies WHERE phone = ? AND status != 'resolved' AND created_at > ? ORDER BY id DESC LIMIT 1",
            (phone, (current - timedelta(minutes=30)).isoformat(timespec="seconds")),
        ).fetchone()
        if same:
            # لو بعت تاني قبل وصول الإسعاف، نرجّع الإنذار للأدمن ونحدّث البيانات مع الحفاظ على مسار التتبع
            next_stage = same["stage"] if same["stage"] in ("en_route", "arrived") else "pending"
            con.execute(
                "UPDATE emergencies SET name=?, address=?, lat=?, lng=?, accuracy=?, note=?, status='new', stage=?, ack_at=CASE WHEN ?='pending' THEN NULL ELSE ack_at END WHERE id = ?",
                (*fields, next_stage, next_stage, same["id"]),
            )
            row = con.execute("SELECT * FROM emergencies WHERE id = ?", (same["id"],)).fetchone()
            return serialize_emergency(row, current.isoformat(timespec="seconds"), include_key=True)
        if len(hits) >= ER_LIMIT:  # الحد بيتحسب على الطلبات الجديدة بس، مش إعادة الإرسال
            raise HTTPException(429, "طلبات كتير. اتصل بالإسعاف 123 مباشرة")
        _ER_HITS[ip] = hits + [current]
        key = secrets.token_urlsafe(8)
        stamp = current.isoformat(timespec="seconds")
        cur = con.execute(
            """INSERT INTO emergencies (user_id, name, address, lat, lng, accuracy, note, phone, public_key, status, stage, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,'new','pending',?)""",
            (user["id"] if user else None, *fields, phone, key, stamp),
        )
        row = con.execute("SELECT * FROM emergencies WHERE id = ?", (cur.lastrowid,)).fetchone()
    return serialize_emergency(row, stamp, include_key=True)


@app.get("/api/emergencies/my")
def api_my_emergency(user: dict = Depends(current_user)):
    cutoff = (now() - timedelta(hours=6)).isoformat(timespec="seconds")
    with db.connect() as con:
        row = con.execute(
            """SELECT * FROM emergencies
               WHERE user_id = ? AND (status != 'resolved' OR created_at > ?)
               ORDER BY id DESC LIMIT 1""",
            (user["id"], cutoff),
        ).fetchone()
    if not row:
        return {"active": None}
    return {"active": serialize_emergency(row, include_key=True)}


@app.get("/api/emergency/{emergency_id}")
def api_emergency_status(emergency_id: int, key: str):
    with db.connect() as con:
        row = con.execute("SELECT * FROM emergencies WHERE id = ? AND public_key = ?",
                          (emergency_id, key)).fetchone()
    if not row:
        raise HTTPException(404, "الطلب غير موجود")
    return serialize_emergency(row)


@app.post("/api/emergency/{emergency_id}/location")
def api_emergency_location(emergency_id: int, body: EmergencyLocIn):
    with db.connect() as con:
        row = con.execute("SELECT * FROM emergencies WHERE id = ? AND public_key = ?",
                          (emergency_id, body.key)).fetchone()
        if not row:
            raise HTTPException(404, "الطلب غير موجود")
        if row["status"] == "resolved":
            raise HTTPException(400, "تم إنهاء الطلب بالفعل")
        eta = row["eta_minutes"]
        if row["amb_lat"] is not None and row["amb_lng"] is not None and row["stage"] == "en_route":
            dist = db.haversine_km(body.lat, body.lng, row["amb_lat"], row["amb_lng"])
            eta = db.estimate_eta_minutes(dist)
        con.execute(
            "UPDATE emergencies SET lat = ?, lng = ?, accuracy = ?, eta_minutes = ? WHERE id = ?",
            (body.lat, body.lng, body.accuracy, eta, emergency_id),
        )
        updated = con.execute("SELECT * FROM emergencies WHERE id = ?", (emergency_id,)).fetchone()
    return serialize_emergency(updated)


app.include_router(admin_api.create_router(now, build_context, to24))


@app.get("/admin")
def admin_page():
    return FileResponse(BASE / "admin.html")


@app.get("/manifest.webmanifest")
def pwa_manifest():
    return FileResponse(BASE / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/sw.js")
def pwa_service_worker():
    return FileResponse(
        BASE / "sw.js",
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


@app.get("/favicon.ico")
def pwa_favicon():
    return FileResponse(BASE / "icons" / "favicon-32.png", media_type="image/png")


@app.get("/icons/{filename}")
def pwa_icon(filename: str):
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(400, "Invalid filename")
    target = BASE / "icons" / filename
    if not target.is_file():
        raise HTTPException(404, "Icon not found")
    media = "image/svg+xml" if filename.endswith(".svg") else "image/png"
    return FileResponse(target, media_type=media)


def _local_ip() -> str:
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


if __name__ == "__main__":
    import uvicorn

    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))
    print("الشات بوت: " + (f"ذكاء اصطناعي ({LLM_MODEL})" if LLM_API_KEY else "وضع القواعد (مفيش LLM_API_KEY)"))
    print(f"قاعدة البيانات: {db.DB_FILE.name}")
    print(f"على الكمبيوتر: http://127.0.0.1:{port}  أو  http://localhost:{port}")
    print(f"على الموبايل (نفس الواي فاي): http://{_local_ip()}:{port}")
    uvicorn.run(app, host=host, port=port)
