"""Notification channel dispatchers: WxPusher, SMTP Email, PushPlus, and failure self-alert."""

from __future__ import annotations

import os
import re
import smtplib
import ssl
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any

from weather_brief.renderer import markdown_to_email_html
from weather_brief.utils import HTTP_TIMEOUT, http_post_json


def send_pushplus(token: str, title: str, content: str) -> dict[str, Any]:
    resp = http_post_json(
        "https://www.pushplus.plus/send",
        {
            "token": token.strip(),
            "title": title,
            "content": content,
            "template": "markdown",
        },
    )
    if resp.get("code") != 200:
        raise RuntimeError(f"PushPlus send failed: code={resp.get('code')} msg={resp.get('msg')}")
    return resp


def send_wxpusher(app_token: str, uids_raw: str, title: str, content: str) -> dict[str, Any]:
    uids = [u.strip() for u in re.split(r"[,;\s]+", uids_raw.strip()) if u.strip()]
    if not uids:
        raise RuntimeError("WXPUSHER_UID is empty.")
    resp = http_post_json(
        "https://wxpusher.zjiecode.com/api/send/message",
        {
            "appToken": app_token.strip(),
            "summary": title[:99],
            "content": content,
            "contentType": 3,
            "uids": uids,
        },
    )
    if resp.get("code") != 1000:
        raise RuntimeError(f"WxPusher send failed: code={resp.get('code')} msg={resp.get('msg')}")
    return resp


def infer_smtp_host(user_email: str) -> str:
    domain = user_email.strip().split("@")[-1].lower() if "@" in user_email else ""
    known = {
        "qq.com": "smtp.qq.com",
        "foxmail.com": "smtp.qq.com",
        "163.com": "smtp.163.com",
        "126.com": "smtp.126.com",
        "gmail.com": "smtp.gmail.com",
        "outlook.com": "smtp-mail.outlook.com",
        "hotmail.com": "smtp-mail.outlook.com",
    }
    return known.get(domain, f"smtp.{domain}" if domain else "")


def send_email_smtp(
    smtp_user: str,
    smtp_pass: str,
    title: str,
    content: str,
    smtp_host: str = "",
    smtp_port: int = 465,
    smtp_to: str = "",
) -> None:
    host = smtp_host.strip() or infer_smtp_host(smtp_user)
    if not host:
        raise RuntimeError("Missing SMTP_HOST (could not infer from SMTP_USER).")
    recipients = (
        [r.strip() for r in re.split(r"[,;\s]+", smtp_to.strip()) if r.strip()]
        if smtp_to.strip()
        else [smtp_user.strip()]
    )

    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(title, "utf-8")
    msg["From"] = smtp_user.strip()
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(content, "plain", "utf-8"))
    msg.attach(MIMEText(markdown_to_email_html(content), "html", "utf-8"))

    tls_ctx = ssl.create_default_context()
    if smtp_port == 587:
        with smtplib.SMTP(host, smtp_port, timeout=HTTP_TIMEOUT) as server:
            server.starttls(context=tls_ctx)
            server.login(smtp_user.strip(), smtp_pass.strip())
            server.sendmail(smtp_user.strip(), recipients, msg.as_string())
    else:
        with smtplib.SMTP_SSL(host, smtp_port, timeout=HTTP_TIMEOUT, context=tls_ctx) as server:
            server.login(smtp_user.strip(), smtp_pass.strip())
            server.sendmail(smtp_user.strip(), recipients, msg.as_string())


def resolve_notify_channel(env: dict[str, str] | None = None) -> str:
    env_map = os.environ if env is None else env
    explicit = (env_map.get("NOTIFY_CHANNEL") or "").strip().lower()
    if explicit in ("wxpusher", "email", "pushplus"):
        return explicit
    if (env_map.get("WXPUSHER_APP_TOKEN") or "").strip() and (env_map.get("WXPUSHER_UID") or "").strip():
        return "wxpusher"
    if (env_map.get("SMTP_USER") or "").strip() and (env_map.get("SMTP_PASS") or "").strip():
        return "email"
    if (env_map.get("PUSHPLUS_TOKEN") or "").strip():
        return "pushplus"
    return "none"


def dispatch_notification(title: str, content: str, env: dict[str, str] | None = None) -> str:
    env_map = os.environ if env is None else env
    channel = resolve_notify_channel(env_map)
    if channel == "wxpusher":
        send_wxpusher(
            env_map.get("WXPUSHER_APP_TOKEN", ""),
            env_map.get("WXPUSHER_UID", ""),
            title,
            content,
        )
        return "wxpusher"
    if channel == "email":
        port_raw = (env_map.get("SMTP_PORT") or "465").strip()
        send_email_smtp(
            smtp_user=env_map.get("SMTP_USER", ""),
            smtp_pass=env_map.get("SMTP_PASS", ""),
            title=title,
            content=content,
            smtp_host=env_map.get("SMTP_HOST", ""),
            smtp_port=int(port_raw) if port_raw.isdigit() else 465,
            smtp_to=env_map.get("SMTP_TO", ""),
        )
        return "email"
    if channel == "pushplus":
        send_pushplus(env_map.get("PUSHPLUS_TOKEN", ""), title, content)
        return "pushplus"
    raise SystemExit(
        "No notification channel configured. Set WXPUSHER_APP_TOKEN+WXPUSHER_UID, "
        "SMTP_USER+SMTP_PASS, or PUSHPLUS_TOKEN (or pass --dry-run)."
    )


def send_failure_alert(
    run_url: str = "",
    mode: str = "",
    failure_summary: str = "",
    env: dict[str, str] | None = None,
) -> str | None:
    """Send a minimal, privacy-safe failure notice when a scheduled workflow fails."""
    env_map = os.environ if env is None else env
    channel = resolve_notify_channel(env_map)
    if channel == "none":
        return None
    title = "⚠️ daily-weather-push 运行失败"
    lines = [
        "### 天气简报定时任务异常",
        f"- 模式：`{mode or 'unknown'}`",
    ]
    safe_summary = failure_summary.strip()
    if safe_summary and re.fullmatch(r"[A-Za-z0-9_=.: -]{1,120}", safe_summary):
        lines.append(f"- 诊断：`{safe_summary}`")
    lines.append("- 请打开 GitHub Actions 查看具体报错日志。")
    if run_url:
        lines.append(f"- 运行链接：{run_url}")
    return dispatch_notification(title, "\n".join(lines), env=env_map)
