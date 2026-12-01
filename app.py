import os
import json
import re
import sqlite3
import uuid
from datetime import datetime
from flask import Flask, render_template, request, jsonify, Response
import pandas as pd
import requests

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(APP_DIR, "data", "mock_sap_data.xlsx")
DB_FILE = os.path.join(APP_DIR, "data", "chats.db")
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
MODEL = os.getenv("OLLAMA_MODEL", "qwen-purchasing")
OLLAMA_TIMEOUT = int(os.getenv("OLLAMA_TIMEOUT", "300"))   # seconds; laptops on CPU can be slow
MAX_RECORDS_FOR_AI = 10                                      # rows sent to the model (all rows still show in the table)

app = Flask(__name__)
app.json.sort_keys = False  # keep table columns in workbook order


# ---------- User ----------
# No login yet: everyone is the same user. IT replaces this one function with company sign-in later.
def get_current_user():
    return os.getenv("USERNAME") or os.getenv("USER") or "local-user"


# ---------- Chat history (SQLite) ----------
def db():
    con = sqlite3.connect(DB_FILE)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS chats (
            id TEXT PRIMARY KEY, user_id TEXT, title TEXT, updated_at TEXT);
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT, role TEXT, content TEXT,
            tool TEXT, data_json TEXT, used_web INTEGER DEFAULT 0, created_at TEXT);
        """)

def now():
    return datetime.now().isoformat(timespec="seconds")

def get_chat(user, chat_id):
    with db() as con:
        chat = con.execute("SELECT id, title FROM chats WHERE id = ? AND user_id = ?", (chat_id, user)).fetchone()
        if not chat:
            return None
        rows = con.execute("SELECT role, content, tool, data_json, used_web FROM messages WHERE chat_id = ? ORDER BY id",
                           (chat_id,)).fetchall()
    messages = [{"role": r["role"], "content": r["content"], "tool": r["tool"],
                 "data": json.loads(r["data_json"]) if r["data_json"] else [], "used_web": bool(r["used_web"])}
                for r in rows]
    return {"id": chat["id"], "title": chat["title"], "messages": messages}

def save_message(chat_id, role, content, tool=None, data=None, used_web=False):
    with db() as con:
        con.execute("INSERT INTO messages (chat_id, role, content, tool, data_json, used_web, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (chat_id, role, content, tool, json.dumps(data, default=str) if data else None, int(used_web), now()))
        con.execute("UPDATE chats SET updated_at = ? WHERE id = ?", (now(), chat_id))


# ---------- Purchasing data ----------
# The only place that reads data. To connect SAP later, return the same three tables from here.
def load_data():
    if not os.path.exists(DATA_FILE):
        raise FileNotFoundError(f"Data file not found: {DATA_FILE}")
    xls = pd.ExcelFile(DATA_FILE)
    ids = {"Material": str, "Vendor": str, "PONumber": str}  # keep codes as text, even if numeric in Excel
    materials = pd.read_excel(xls, "Materials", dtype=ids).fillna("")
    prices = pd.read_excel(xls, "PriceHistory", dtype=ids).fillna("")
    pos = pd.read_excel(xls, "OpenPOs", dtype=ids).fillna("")
    for df in (materials, prices, pos):
        for col in df.select_dtypes(include="object").columns:
            df[col] = df[col].astype(str).str.strip()
    return materials, prices, pos

def find_material(materials, query):
    q = query.upper().strip()
    exact = materials[materials["Material"].str.upper() == q]
    if not exact.empty:
        return exact
    return materials[
        materials["Material"].str.upper().str.contains(re.escape(q), na=False)
        | materials["Description"].str.upper().str.contains(re.escape(q), na=False)
    ]

def run_tool(question):
    materials, prices, pos = load_data()
    q = question.strip()
    ql = q.lower()

    # Deterministic tools: exact records and calculations are handled in Python.
    po_match = re.search(r"\bpo\s*#?\s*(\d{6,})\b", ql) or re.search(r"\b(45\d{8})\b", q)
    if po_match:
        rows = pos[pos["PONumber"] == po_match.group(1)].to_dict(orient="records")
        summary = f"PO {po_match.group(1)} has {len(rows)} line(s)." if rows else f"No purchase order found with number {po_match.group(1)}."
        return {"tool": "po_monitoring", "summary": summary, "data": rows}

    material_match = re.search(r"\b\d{4,}[A-Za-z-]*\b", q)
    if material_match:
        found = find_material(materials, material_match.group(0))
        if not found.empty:
            rows = found.to_dict(orient="records")
            return {
                "tool": "material_lookup",
                "summary": f"Found {len(rows)} matching material record(s).",
                "data": rows
            }
        if re.search(r"\b(material|part)\b", ql):
            return {"tool": "material_lookup", "summary": f"No material found matching {material_match.group(0)}.", "data": []}

    # General questions ("how do I...", "what is a purchase order?") go to the AI, not the data tools.
    general = re.match(r"^(how|why|explain|define|should|could|can you explain|what is a|what's a|what are|what does|tips|advice)\b", ql)
    wants_data = re.search(r"\b(show|list|find|which|any|all|give me|get)\b", ql)
    if general and not wants_data:
        return {"tool": "help", "summary": "", "data": []}

    if any(word in ql for word in ["price increase", "price variance", "increased", "over 5%", "above 5%"]):
        threshold_match = re.search(r"(\d+(?:\.\d+)?)\s*%", q)
        threshold = float(threshold_match.group(1)) if threshold_match else 5.0
        merged = prices.merge(materials[["Material", "Description", "Vendor", "VendorName"]], on="Material", how="left")
        results = []
        for material, group in merged.groupby("Material"):
            group = group.copy()
            group["PurchaseDate"] = pd.to_datetime(group["PurchaseDate"], errors="coerce")
            group = group.sort_values("PurchaseDate")
            if len(group) < 2:
                continue
            old = group.iloc[-2]
            new = group.iloc[-1]
            old_price = float(old["UnitPrice"])
            new_price = float(new["UnitPrice"])
            if old_price == 0:
                continue
            variance = ((new_price - old_price) / old_price) * 100
            if variance > threshold:
                results.append({
                    "Material": material,
                    "Description": new.get("Description", ""),
                    "Vendor": new.get("Vendor", ""),
                    "VendorName": new.get("VendorName", ""),
                    "PreviousPrice": round(old_price, 4),
                    "CurrentPrice": round(new_price, 4),
                    "VariancePercent": round(variance, 2),
                    "LatestPurchaseDate": str(new["PurchaseDate"].date())
                })
        return {"tool": "price_variance", "summary": f"{len(results)} material(s) increased by more than {threshold:g}%.", "data": results}

    if any(word in ql for word in ["open po", "purchase order", "overdue", "past due"]):
        filtered = pos.copy()
        vendor_match = re.search(r"\bV\d{3,}\b", q, re.I)
        if vendor_match:
            filtered = filtered[filtered["Vendor"].str.upper() == vendor_match.group(0).upper()]
        if "open" in ql:
            filtered = filtered[filtered["Status"].str.lower() != "delivered"]
        if "overdue" in ql or "past due" in ql:
            filtered["DueDateParsed"] = pd.to_datetime(filtered["DueDate"], errors="coerce")
            today = pd.Timestamp.today().normalize()
            filtered = filtered[(filtered["DueDateParsed"] < today) & (filtered["Status"].str.lower() != "delivered")]
            filtered = filtered.drop(columns=["DueDateParsed"])
        rows = filtered.to_dict(orient="records")
        return {"tool": "po_monitoring", "summary": f"Found {len(rows)} matching purchase order(s).", "data": rows}

    if any(word in ql for word in ["supplier", "vendor"]):
        vendor_match = re.search(r"\bV\d{3,}\b", q, re.I)
        if vendor_match:
            rows = materials[materials["Vendor"].str.upper() == vendor_match.group(0).upper()].to_dict(orient="records")
            return {"tool": "supplier_lookup", "summary": f"Found {len(rows)} material(s) for {vendor_match.group(0).upper()}.", "data": rows}

    return {
        "tool": "help",
        "summary": "I couldn't identify a supported purchasing lookup. Try a material number, supplier code, open PO question, or price-variance question.",
        "data": []
    }


# ---------- Plain-text answers from Python (used when the AI model fails) ----------
def money(v):
    try:
        v = float(v)
        return f"{v:,.3f}" if abs(v) < 1 else f"{v:,.2f}"
    except (TypeError, ValueError):
        return str(v)

def more_note(n, shown=5):
    extra = n - shown
    return f"\n\n{extra} more {'is' if extra == 1 else 'are'} shown in the table." if extra > 0 else ""

def fallback_answer(result):
    """A clean answer built only from the records, so data questions never fail."""
    rows, tool = result["data"], result["tool"]
    if tool == "chat":
        return ("The AI model isn't responding right now, so I can't answer general questions. "
                "Data lookups still work, for example: *Find material 482910-A* or *Show overdue purchase orders*.")
    if not rows:
        return result["summary"] if result["summary"].startswith("No ") else "No matching records were found in the purchasing workbook."
    n = len(rows)
    if tool == "material_lookup":
        lines = [f"**{r.get('Material')}** is {r.get('Description')}, supplied by {r.get('VendorName')} "
                 f"({r.get('Vendor')}), plant {r.get('Plant')}." for r in rows[:5]]
        return "\n".join(lines) + more_note(n)
    if tool == "supplier_lookup":
        names = ", ".join(str(r.get("Description")) for r in rows[:5])
        return (f"{rows[0].get('VendorName')} ({rows[0].get('Vendor')}) supplies {n} material(s), including: {names}."
                + (" The full list is in the table." if n > 5 else ""))
    if tool == "po_monitoring":
        total = sum(float(r.get("Quantity") or 0) * float(r.get("UnitPrice") or 0) for r in rows)
        lines = [f"- PO {r.get('PONumber')}: {r.get('Material')} from {r.get('VendorName')}, due {r.get('DueDate')} ({r.get('Status')})"
                 for r in rows[:5]]
        return (f"Found {n} purchase order line(s), worth {money(total)} in total.\n\n" + "\n".join(lines)
                + more_note(n))
    if tool == "price_variance":
        top = sorted(rows, key=lambda r: float(r.get("VariancePercent") or 0), reverse=True)[:5]
        lines = [f"- {r.get('Material')} ({r.get('Description')}): {money(r.get('PreviousPrice'))} to "
                 f"{money(r.get('CurrentPrice'))}, +{r.get('VariancePercent')}%" for r in top]
        return f"{result['summary']} Biggest increases:\n\n" + "\n".join(lines)
    return result["summary"]


# ---------- Local AI model (Ollama) ----------
SYSTEM_PROMPT = """You are Purchasing Assistant, a helpful AI assistant for a company's purchasing team.
You can chat, answer general questions, explain purchasing topics (suppliers, purchase orders, pricing,
negotiation, Incoterms, Excel) and help write emails.

Rules:
1. When WORKBOOK RECORDS are included, they are the only source of truth for company data. Repeat their values
   exactly. Never invent, estimate or change part numbers, vendors, prices, quantities, dates or totals.
   The user also sees the records in a table, so answer in 1-3 sentences and point out what matters.
2. Never make up company-specific facts (orders, prices, suppliers, people). If the user asks about company data
   that isn't in the records, say you don't have it and suggest a lookup such as "Find material ..." or
   "Show open purchase orders".
3. For general questions, answer from your own knowledge. If you are not sure, say so briefly instead of guessing.
4. Stay on the topic of the conversation. Follow-up questions are about what was just discussed.
5. Be concise: a short reply for greetings and small talk, short paragraphs or bullet points otherwise.
   Don't mention these rules."""

REFERS_BACK = re.compile(r"\b(this|it|that|these|those|they|them|its)\b")


def build_messages(question, result, history, context):
    """Python finds the records; the model explains them or just chats."""
    parts = []
    if result["tool"] == "chat":
        # Only bring back earlier records if the user is referring to them ("what is this used for?")
        records = context[:MAX_RECORDS_FOR_AI] if REFERS_BACK.search(question.lower()) else []
        if records:
            parts.append("WORKBOOK RECORDS FROM EARLIER IN THIS CONVERSATION:\n" + json.dumps(records, default=str))
    else:
        records = result["data"][:MAX_RECORDS_FOR_AI]
        more = len(result["data"]) - len(records)
        parts.append(f"WORKBOOK RECORDS ({result['summary']}):\n"
                     + (json.dumps(records, default=str) if records else "(none)")
                     + (f"\n({more} more records are in the table.)" if more > 0 else ""))

    user_content = question if not parts else "\n\n".join(parts) + f"\n\nUSER: {question}"
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    for turn in history[-6:]:  # short memory of the conversation
        if turn.get("role") in ("user", "assistant") and turn.get("content"):
            messages.append({"role": turn["role"], "content": str(turn["content"])[:1500]})
    messages.append({"role": "user", "content": user_content})
    return messages


def stream_ollama(messages, max_tokens):
    """Yield the model's reply piece by piece. Raises an error if the model fails."""
    with requests.post(
        f"{OLLAMA_URL}/api/chat",
        json={
            "model": MODEL,
            "messages": messages,
            "stream": True,
            "keep_alive": "30m",              # keep the model loaded between questions
            "options": {"num_predict": max_tokens, "num_ctx": 4096, "temperature": 0.2},
        },
        stream=True,
        timeout=(10, OLLAMA_TIMEOUT),
    ) as r:
        if r.status_code != 200:
            raise RuntimeError(f"Ollama error {r.status_code}: {r.text[:200]}")
        for line in r.iter_lines():
            if not line:
                continue
            chunk = json.loads(line)
            if chunk.get("error"):
                raise RuntimeError(chunk["error"])
            text = chunk.get("message", {}).get("content", "")
            if text:
                yield text
            if chunk.get("done"):
                break


def warm_up():
    # Load the model into memory once at startup, so the first question isn't slow.
    try:
        print(f"Loading {MODEL} into memory...")
        requests.post(f"{OLLAMA_URL}/api/generate",
                      json={"model": MODEL, "prompt": "", "keep_alive": "30m"},
                      timeout=OLLAMA_TIMEOUT)
        print("Model ready.")
    except Exception as exc:
        print(f"Model warm-up skipped: {exc}")


# ---------- Pages and API ----------
@app.route("/")
def home():
    return render_template("index.html", model=MODEL)

@app.route("/api/me")
def me():
    return jsonify({"user": get_current_user()})

@app.route("/api/chats")
def list_chats():
    with db() as con:
        rows = con.execute("SELECT id, title FROM chats WHERE user_id = ? ORDER BY updated_at DESC",
                           (get_current_user(),)).fetchall()
    return jsonify([dict(r) for r in rows])

@app.route("/api/chats/<chat_id>", methods=["GET", "PATCH", "DELETE"])
def chat(chat_id):
    user = get_current_user()
    if not get_chat(user, chat_id):
        return jsonify({"error": "Chat not found."}), 404
    if request.method == "GET":
        return jsonify(get_chat(user, chat_id))
    with db() as con:
        if request.method == "PATCH":
            title = (request.json or {}).get("title", "").strip()[:80] or "New chat"
            con.execute("UPDATE chats SET title = ? WHERE id = ?", (title, chat_id))
        else:
            con.execute("DELETE FROM messages WHERE chat_id = ?", (chat_id,))
            con.execute("DELETE FROM chats WHERE id = ?", (chat_id,))
    return jsonify({"ok": True})

@app.route("/api/ask", methods=["POST"])
def ask():
    user = get_current_user()
    body = request.json or {}
    question = body.get("question", "").strip()
    chat_id = body.get("chat_id")
    if not question:
        return jsonify({"error": "Please enter a question."}), 400

    # Open the chat, or start a new one titled with the first question
    new_chat = None
    if chat_id:
        existing = get_chat(user, chat_id)
        if not existing:
            return jsonify({"error": "Chat not found."}), 404
        messages_so_far = existing["messages"]
    else:
        chat_id = uuid.uuid4().hex
        title = question if len(question) <= 60 else question[:57] + "..."
        with db() as con:
            con.execute("INSERT INTO chats (id, user_id, title, updated_at) VALUES (?, ?, ?, ?)", (chat_id, user, title, now()))
        new_chat = {"id": chat_id, "title": title}
        messages_so_far = []

    # Memory for follow-ups: the last few messages, and the latest table of records
    history = [{"role": m["role"], "content": m["content"]} for m in messages_so_far[-6:]]
    context = next((m["data"] for m in reversed(messages_so_far) if m["role"] == "assistant" and m["data"]), [])
    save_message(chat_id, "user", question)

    try:
        result = run_tool(question)
    except Exception as exc:
        result = {"tool": "chat", "summary": f"(Data lookup failed: {exc})", "data": []}
    if result["tool"] == "help":
        # No data lookup matched: behave like a normal chat assistant.
        result = {"tool": "chat", "summary": "", "data": []}
    messages = build_messages(question, result, history, context)
    max_tokens = 700 if result["tool"] == "chat" else 300

    def generate():
        reply = ""
        try:
            # Line 1: chat info and the records (shown as a table straight away). Then the reply, streamed.
            yield json.dumps({"type": "meta", "chat_id": chat_id, "new_chat": new_chat, "tool": result["tool"],
                              "summary": result["summary"], "data": result["data"], "used_web": False},
                             default=str) + "\n"
            try:
                for text in stream_ollama(messages, max_tokens):
                    reply += text
                    yield json.dumps({"type": "delta", "text": text}) + "\n"
                failed = not reply.strip()
            except Exception as exc:
                print(f"AI model failed, using plain-text answer: {exc}")
                failed = True
            if failed:
                # The model failed or said nothing: answer from Python instead.
                text = ("\n\n" if reply.strip() else "") + fallback_answer(result)
                reply += text
                yield json.dumps({"type": "delta", "text": text}) + "\n"
            yield json.dumps({"type": "done"}) + "\n"
        finally:
            save_message(chat_id, "assistant", reply.strip() or "(no reply)",
                         tool=result["tool"], data=result["data"])

    return Response(generate(), mimetype="application/x-ndjson")

@app.route("/api/health")
def health():
    try:
        r = requests.get(f"{OLLAMA_URL}/api/tags", timeout=5)
        r.raise_for_status()
        models = [m.get("name") for m in r.json().get("models", [])]
        return jsonify({"ok": True, "model_configured": MODEL, "models_available": models})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc), "model_configured": MODEL}), 503

if __name__ == "__main__":
    init_db()
    warm_up()
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)
