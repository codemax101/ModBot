import os
from flask import Flask
from threading import Thread

app = Flask(__name__)

@app.route("/")
def home():
    return "Clan Bot is online!"

@app.route("/health")
def health():
    return {"status": "online"}

def run():
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", 8080)),
        debug=False,
        use_reloader=False
    )

def keep_alive():
    server = Thread(target=run, daemon=True)
    server.start()
