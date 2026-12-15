"""Alerts to whoever runs the server: a push notification, an email, or both.

Used by the app (as the asterisk user) and by the monitoring scripts (as root from cron), so
this file touches no database and imports nothing from the rest of the app. Settings live in
data/alerts.json and are edited in the admin app under Settings, Alerts.

  push_url    Any https address that accepts a posted message. The easy choice is ntfy:
              install the free ntfy app, subscribe to a hard-to-guess topic, and use
              https://ntfy.sh/<that-topic>. Slack, Discord and Google Chat webhooks also work.
  email_to    Where to send email. Needs the smtp_* settings of any ordinary mail account
              (for Gmail: smtp.gmail.com, port 587, and an "app password").
"""
import json
import os
import smtplib
import ssl
import urllib.request
from email.message import EmailMessage
from pathlib import Path

DATA_DIR = Path(os.environ.get("CURLYLINE_DATA_DIR") or Path(__file__).resolve().parent / "data")
ALERTS_FILE = DATA_DIR / "alerts.json"
FIELDS = ("push_url", "email_to", "smtp_host", "smtp_port", "smtp_user", "smtp_pass", "email_from")


def load():
    try:
        cfg = json.loads(ALERTS_FILE.read_text())
        return {k: str(cfg.get(k) or "").strip() for k in FIELDS}
    except Exception:
        return {k: "" for k in FIELDS}


def save(cfg):
    clean = {k: str(cfg.get(k) or "").strip() for k in FIELDS}
    ALERTS_FILE.write_text(json.dumps(clean, indent=2))
    try:
        os.chmod(ALERTS_FILE, 0o600)
    except OSError:
        pass
    return clean


def validate(cfg):
    """Return a plain-language problem with these settings, or None."""
    url = cfg.get("push_url", "")
    if url and not url.startswith("https://"):
        return "The notification address must start with https://"
    if cfg.get("email_to"):
        if "@" not in cfg["email_to"]:
            return "That email address does not look right"
        if not (cfg.get("smtp_host") and cfg.get("smtp_user") and cfg.get("smtp_pass")):
            return "Email needs the mail server, the account name and its password"
        if cfg.get("smtp_port") and not cfg["smtp_port"].isdigit():
            return "The mail server port must be a number (587 is usual)"
    return None


def configured(cfg=None):
    cfg = cfg or load()
    return bool(cfg["push_url"] or (cfg["email_to"] and cfg["smtp_host"]))


def _push(url, subject, body):
    host = url.split("/")[2].lower()
    if "discord" in host:
        data, headers = json.dumps({"content": f"{subject}\n{body}"[:1900]}).encode(), {"Content-Type": "application/json"}
    elif "slack.com" in host or "googleapis.com" in host:
        data, headers = json.dumps({"text": f"{subject}\n{body}"}).encode(), {"Content-Type": "application/json"}
    else:   # ntfy and anything that takes plain text; header values must be ASCII
        data, headers = body.encode(), {"Title": subject.encode("ascii", "ignore").decode(), "Content-Type": "text/plain; charset=utf-8"}
    headers["User-Agent"] = "curlyline"
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=15) as r:
        r.read()


def _email(cfg, subject, body):
    msg = EmailMessage()
    msg["Subject"], msg["To"] = subject, cfg["email_to"]
    msg["From"] = cfg["email_from"] or cfg["smtp_user"]
    msg.set_content(body)
    port = int(cfg["smtp_port"] or 587)
    ctx = ssl.create_default_context()
    if port == 465:
        server = smtplib.SMTP_SSL(cfg["smtp_host"], port, timeout=20, context=ctx)
    else:
        server = smtplib.SMTP(cfg["smtp_host"], port, timeout=20)
        server.starttls(context=ctx)
    try:
        server.login(cfg["smtp_user"], cfg["smtp_pass"])
        server.send_message(msg)
    finally:
        server.quit()


def send(subject, body, cfg=None):
    """Send by every configured route. Returns [(route, worked, detail)]; never raises."""
    cfg = cfg or load()
    results = []
    if cfg["push_url"].startswith("https://"):
        try:
            _push(cfg["push_url"], subject, body)
            results.append(("notification", True, ""))
        except Exception as e:
            results.append(("notification", False, str(e)[:200]))
    if cfg["email_to"] and cfg["smtp_host"]:
        try:
            _email(cfg, subject, body)
            results.append(("email", True, ""))
        except Exception as e:
            results.append(("email", False, str(e)[:200]))
    return results


def register(app, req_admin):
    """Admin API for the settings above."""
    from fastapi import Depends, HTTPException

    def public(cfg):
        out = {k: cfg[k] for k in FIELDS if k != "smtp_pass"}
        out["smtp_pass_set"] = bool(cfg["smtp_pass"])
        out["configured"] = configured(cfg)
        return out

    @app.get("/api/alert-settings")
    def get_alert_settings(user=Depends(req_admin)):
        return public(load())

    @app.put("/api/alert-settings")
    def put_alert_settings(body: dict, user=Depends(req_admin)):
        old = load()
        cfg = {k: str(body.get(k, old[k]) or "").strip() for k in FIELDS}
        if not body.get("smtp_pass"):
            cfg["smtp_pass"] = old["smtp_pass"]      # blank means "keep the one already saved"
        problem = validate(cfg)
        if problem:
            raise HTTPException(400, problem)
        return public(save(cfg))

    @app.post("/api/alert-settings/test")
    def test_alert_settings(user=Depends(req_admin)):
        cfg = load()
        if not configured(cfg):
            raise HTTPException(400, "No alerts are set up yet")
        results = send("CurlyLine test alert", "If you can read this, alerts from your CurlyLine server are working.", cfg)
        return {"ok": all(ok for _, ok, _ in results), "results": [{"route": r, "ok": ok, "detail": d} for r, ok, d in results]}
