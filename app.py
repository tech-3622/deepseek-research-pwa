import os
import sqlite3
import requests
import re
import html
import urllib.parse
import xml.etree.ElementTree as ET
from flask import Flask, request, jsonify, send_from_directory

app = Flask(__name__, static_folder="static")

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "YOUR_GROQ_API_KEY_HERE")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"
DEFAULT_MODEL = "llama-3.3-70b-versatile"
DB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chat_history.db")

def init_db():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    role TEXT,
                    content TEXT,
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                )''')
    conn.commit()
    conn.close()

init_db()

def search_web_bulletproof(query):
    results = []
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

    # Google News RSS
    try:
        encoded_q = urllib.parse.quote(query)
        rss_url = f"https://news.google.com/rss/search?q={encoded_q}&hl=en-US&gl=US&ceid=US:en"
        res = requests.get(rss_url, headers=headers, timeout=6)
        if res.status_code == 200:
            root = ET.fromstring(res.text)
            for item in root.findall(".//item")[:4]:
                title = item.find("title").text if item.find("title") is not None else ""
                pub_date = item.find("pubDate").text if item.find("pubDate") is not None else ""
                if title:
                    clean_title = re.sub(r'<[^>]+>', '', title)
                    results.append(f"- {html.unescape(clean_title)} ({pub_date})")
    except Exception:
        pass

    # Wikipedia API
    if len(results) < 2:
        try:
            wiki_url = f"https://en.wikipedia.org/w/api.php?action=query&list=search&srsearch={urllib.parse.quote(query)}&utf8=&format=json"
            w_res = requests.get(wiki_url, headers=headers, timeout=5)
            if w_res.status_code == 200:
                for item in w_res.json().get("query", {}).get("search", [])[:2]:
                    snippet = re.sub(r'<[^>]+>', '', item.get("snippet", ""))
                    results.append(f"- {item.get('title')}: {html.unescape(snippet)}")
        except Exception:
            pass

    return "\n".join(results)

@app.route("/")
def index():
    return send_from_directory("static", "index.html")

@app.route("/<path:path>")
def static_proxy(path):
    return send_from_directory("static", path)

@app.route("/models", methods=["GET"])
def get_models():
    headers = {"Authorization": f"Bearer {GROQ_API_KEY}"}
    try:
        res = requests.get(GROQ_MODELS_URL, headers=headers, timeout=10)
        data = res.json().get("data", [])
        
        # Filter strictly for chat models only (exclude guards, classifiers, embeds, whisper)
        blocked_keywords = ["guard", "whisper", "embed", "safeguard", "vision", "calibration"]
        chat_models = [
            m for m in data 
            if not any(bad in m["id"].lower() for bad in blocked_keywords)
        ]
        return jsonify(chat_models)
    except Exception:
        return jsonify([{"id": DEFAULT_MODEL}, {"id": "llama-3.1-8b-instant"}])

@app.route("/history", methods=["GET"])
def get_history():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("SELECT role, content FROM messages ORDER BY id ASC")
    rows = c.fetchall()
    conn.close()
    return jsonify([{"role": r[0], "content": r[1].replace("*", "")} for r in rows])

@app.route("/chat", methods=["POST"])
def chat():
    user_msg = request.json.get("message", "").strip()
    selected_model = request.json.get("model") or DEFAULT_MODEL
    
    # If a guard model slipped in, force default chat model
    if "guard" in selected_model.lower() or not selected_model.strip():
        selected_model = DEFAULT_MODEL

    if not user_msg:
        return jsonify({"error": "Empty message"}), 400

    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("INSERT INTO messages (role, content) VALUES (?, ?)", ("user", user_msg))
    conn.commit()

    search_keywords = ["search", "browse", "latest", "today", "news", "current", "who is", "what is", "updates"]
    needs_search = any(kw in user_msg.lower() for kw in search_keywords)

    web_intel = ""
    clean_query = user_msg
    if needs_search:
        clean_query = re.sub(r'(?i)(search the web for|search for|browse the web for|browse for|please search for|find me)', '', user_msg).strip()
        web_intel = search_web_bulletproof(clean_query or user_msg)

    c.execute("SELECT role, content FROM messages ORDER BY id ASC")
    raw_history = c.fetchall()

    system_prompt = (
        "You are an expert AI research assistant. You have access to real-time live web feeds in the prompt. "
        "Analyze the web data thoroughly and synthesize a comprehensive answer. "
        "Do not use any asterisks (*) anywhere in your reply."
    )

    messages_payload = [{"role": "system", "content": system_prompt}]
    for r in raw_history[:-1]:
        messages_payload.append({"role": r[0], "content": r[1]})

    if web_intel:
        injected_user_prompt = (
            f"=== LIVE WEB INTELLIGENCE RETRIEVED ===\n"
            f"{web_intel}\n"
            f"=======================================\n\n"
            f"Based on the real-time web findings above, answer: \"{clean_query or user_msg}\". "
            f"Do not use asterisks (*)."
        )
    else:
        injected_user_prompt = f"{user_msg}\n(Do not use asterisks in your response)"

    messages_payload.append({"role": "user", "content": injected_user_prompt})

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": selected_model,
        "messages": messages_payload
    }

    try:
        res = requests.post(GROQ_URL, json=payload, headers=headers, timeout=35)
        res_data = res.json()
        if "choices" in res_data:
            bot_reply = res_data["choices"][0]["message"]["content"]
        else:
            bot_reply = f"Error: {res_data.get('error', {}).get('message', str(res_data))}"
    except Exception as e:
        bot_reply = f"Request Failed: {str(e)}"

    bot_reply = bot_reply.replace("*", "")

    c.execute("INSERT INTO messages (role, content) VALUES (?, ?)", ("assistant", bot_reply))
    conn.commit()
    conn.close()

    return jsonify({"reply": bot_reply})
