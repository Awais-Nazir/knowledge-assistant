"""Short prompts for WhatsApp's text-only interaction."""

import re

COPY = {
    "cancelled_visit": (
        "Appointment cancelled",
        "ملاقات منسوخ ہو گئی",
        "Appointment cancel ho gayi",
    ),
    "opt": (
        "Reply YES to book only, or YES ALERTS to also save your number for "
        "WhatsApp reminders and missed visit follow-up. STOP opts out.",
        "صرف بکنگ کے لیے ہاں لکھیں۔ نمبر محفوظ کرنے، یاد دہانی اور چھوٹی ہوئی "
        "ملاقات کے پیغام کے لیے YES ALERTS لکھیں۔ روکنے کے لیے STOP۔",
        "Sirf booking ke liye HAAN, number save karne, reminder aur missed "
        "appointment ke paigham ke liye YES ALERTS likhein. Band karne ke liye STOP.",
    ),
    "off": (
        "Appointment alerts stopped.",
        "یاد دہانی بند ہو گئی۔",
        "Alerts band ho gaye.",
    ),
    "clarify": (
        "Please type that to make sure I understood correctly.",
        "براہ کرم اپنا پیغام لکھ کر بھیجیں۔",
        "Meherbani kar ke apna paigham type karein.",
    ),
    "welcome": (
        "Hello! I’m the AI assistant for {business}.",
        "سلام! میں {business} کا اے آئی معاون ہوں۔",
        "Salam! Main {business} ka AI assistant hoon.",
    ),
    "menu": (
        "Ask a question or type BOOK to see appointments.",
        "سوال پوچھیں یا دستیاب اوقات کے لیے بکنگ لکھیں۔",
        "Sawal poochhein ya waqt dekhne ke liye BOOK likhein.",
    ),
    "callback": (
        "Type CALL for a callback.",
        "کال کی درخواست کے لیے کال لکھیں۔",
        "Callback ke liye CALL likhein.",
    ),
    "stop": (
        "Type CANCEL to discard this request.",
        "درخواست روکنے کے لیے منسوخ لکھیں۔",
        "Is darkhwast ko rokne ke liye CANCEL likhein.",
    ),
    "cancel": (
        "Draft discarded. Existing bookings are unchanged.",
        "درخواست روک دی گئی۔ پہلے کی بکنگ برقرار ہے۔",
        "Darkhwast rok di. Pehli booking barqarar hai.",
    ),
    "slots": (
        "Reply with a time number (Pakistan time).",
        "وقت کا نمبر بھیجیں (پاکستانی وقت)۔",
        "Waqt ka number bhejein (Pakistan time).",
    ),
    "more": (
        "Type MORE for later times.",
        "مزید اوقات کے لیے مزید لکھیں۔",
        "Aur waqt dekhne ke liye MORE likhein.",
    ),
    "empty": (
        "No appointments are available.",
        "اس وقت کوئی وقت دستیاب نہیں۔",
        "Filhal koi waqt khali nahi hai.",
    ),
    "taken": (
        "That time is no longer free.",
        "وہ وقت دستیاب نہیں رہا۔",
        "Wo waqt ab khali nahi hai.",
    ),
    "name": ("Your name?", "آپ کا نام؟", "Aap ka naam?"),
    "email": ("Your email address?", "آپ کا ای میل پتہ؟", "Aap ka email address?"),
    "topic": (
        "What is the appointment for? Avoid private details.",
        "ملاقات کا موضوع؟ ذاتی تفصیل نہ لکھیں۔",
        "Mulaqat kis liye hai? Zaati tafseel na likhein.",
    ),
    "message": (
        "How can the team help?",
        "ٹیم آپ کی کیا مدد کرے؟",
        "Team aap ki kya madad kare?",
    ),
    "lead": (
        "Save your answers and contact details for up to {days} days "
        "so the team can contact you?",
        "کیا رابطے کے لیے آپ کے جوابات اور معلومات {days} دن تک محفوظ کریں؟",
        "Rabtay ke liye aap ke jawab aur contact details {days} din tak save karein?",
    ),
    "number": (
        "This includes your WhatsApp number.",
        "اس میں آپ کا واٹس ایپ نمبر شامل ہے۔",
        "Is mein aap ka WhatsApp number shamil hai.",
    ),
    "book": (
        "Book this time and share your name, email and topic with the team?",
        "اس وقت کی بکنگ کر کے نام، ای میل اور موضوع ٹیم کو بھیجیں؟",
        "Is waqt ki booking kar ke naam, email aur topic team ko bhejein?",
    ),
    "confirm": (
        "Reply YES to confirm or NO to discard.",
        "تصدیق کے لیے ہاں یا روکنے کے لیے نہیں لکھیں۔",
        "Tasdeeq ke liye HAAN ya rokne ke liye NAHI likhein.",
    ),
    "received": (
        "Your callback request was saved.",
        "آپ کی کال کی درخواست محفوظ ہو گئی۔",
        "Aap ki callback ki darkhwast save ho gayi.",
    ),
    "booked": (
        "Appointment confirmed",
        "ملاقات کی تصدیق ہو گئی",
        "Appointment confirm ho gayi",
    ),
    "retry": (
        "Please check your answer and try again.",
        "جواب چیک کر کے دوبارہ بھیجیں۔",
        "Jawab check kar ke dobara bhejein.",
    ),
    "missing": (
        "I can’t confirm that from the published information.",
        "شائع شدہ معلومات سے اس کی تصدیق نہیں ہو سکی۔",
        "Maujooda maloomat se is ki tasdeeq nahi ho saki.",
    ),
    "wait": (
        "I can’t complete this right now. Please try again later.",
        "فی الحال یہ ممکن نہیں۔ بعد میں کوشش کریں۔",
        "Filhal ye mumkin nahi. Baad mein koshish karein.",
    ),
    "changed": (
        "Settings changed. Please start again.",
        "ترتیبات بدل گئی ہیں۔ دوبارہ شروع کریں۔",
        "Settings badal gayi hain. Dobara shuru karein.",
    ),
    "text": (
        "Please send a short text message.",
        "مختصر تحریری پیغام بھیجیں۔",
        "Chhota text message bhejein.",
    ),
    "already": (
        "You already booked a time in this chat.",
        "اس چیٹ میں پہلے ہی بکنگ ہو چکی ہے۔",
        "Is chat mein pehle hi booking ho chuki hai.",
    ),
}


def language(text, previous=0):
    if re.search(r"[\u0621-\u064a\u0671-\u06d3]", text):
        return 1
    if re.search(
        r"\b(kya|kia|kab|kaise|kaisay|kahan|kitn[aeiy]|ki|"
        r"ka|ke|ko|mujh[eay]+|chahiye|cha[hiy]+e|hai[n]?|"
        r"hy|hain|karni|karna|karwa\w*|karein|karo|"
        r"salam|assalam\w*|waqt|mil|lena|len[ia]|haan|"
        r"han|nahi|jee|ji|kal|aaj|roman urdu)\b",
        text,
        re.I,
    ):
        return 2
    if re.search(
        r"\b(english|what|how|where|when|please|can|do|is|i|hello|hi|need|want|are)\b",
        text,
        re.I,
    ):
        return 0
    return previous


def say(state, key, **values):
    return COPY[key][state.get("lang", 0)].format(**values)
