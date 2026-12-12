"""Ownership verification and preferences. Put behind an HTTPS reverse proxy publicly."""

import html
import json
from urllib.parse import parse_qs

from pydantic import ValidationError

from .scheduler import recent
from .schemas import Preferences
from .security import AuthorizationError, rate_limit, require_admin


def create_app(digest):
    subscriptions = digest.subscriptions

    def app(environ, start_response):
        path, method = (
            environ.get("PATH_INFO", "/"),
            environ.get("REQUEST_METHOD", "GET"),
        )
        headers = [
            ("Content-Type", "text/html; charset=utf-8"),
            ("Cache-Control", "no-store"),
            ("Referrer-Policy", "no-referrer"),
            ("X-Content-Type-Options", "nosniff"),
            (
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
            ),
        ]
        try:
            rate_limit(
                digest.repo, "web:" + environ.get("REMOTE_ADDR", "local"), 120, 60
            )
            if path == "/health":
                healthy = recent(digest.repo.state("scheduler_heartbeat"))
                start_response(
                    "200 OK" if healthy else "503 Service Unavailable",
                    [
                        ("Content-Type", "application/json"),
                        ("Cache-Control", "no-store"),
                    ],
                )
                return [json.dumps({"healthy": healthy}).encode()]
            if method not in ("GET", "POST"):
                raise ValueError("Unsupported request method")
            length = int(environ.get("CONTENT_LENGTH") or 0)
            if length < 0 or length > (1024 * 1024 if path == "/api/jobs" else 16384):
                raise ValueError("Request is too large")
            if path == "/api/jobs" and method == "POST":
                require_admin(
                    digest.config,
                    environ.get("HTTP_AUTHORIZATION", "").removeprefix("Bearer "),
                )
                from .sync import import_jobs

                result = import_jobs(
                    digest.config, json.loads(environ["wsgi.input"].read(length))
                )
                start_response("200 OK", [("Content-Type", "application/json")])
                return [json.dumps(result).encode()]
            values = parse_qs(
                environ["wsgi.input"].read(length).decode()
                if method == "POST"
                else environ.get("QUERY_STRING", "")
            )
            token = values.get("token", [""])[0]
            if path not in ("/verify", "/manage", "/unsubscribe"):
                start_response("404 Not Found", headers)
                return [
                    page(
                        "Page not found", "Use a link from your job alerts email."
                    ).encode()
                ]
            purpose = path[1:]
            subscriber = subscriptions.authorize(token, purpose)
            if method == "POST":
                if purpose == "verify":
                    result = subscriptions.verify(token)
                    link = "/manage?token=" + result["management_token"]
                    content = f'<p>Your job alerts are active.</p><a href="{html.escape(link, quote=True)}">Manage preferences</a>'
                elif purpose == "unsubscribe":
                    subscriptions.unsubscribe(token, "unsubscribe")
                    content = "<p>Your job alerts have been stopped.</p>"
                else:
                    p = dict(subscriber["preferences"])
                    for key in Preferences.model_fields:
                        value = values.get(key, [""])[0]
                        if key.startswith("preferred_"):
                            p[key] = [x.strip() for x in value.split(",") if x.strip()]
                        elif key == "minimum_salary":
                            p[key] = float(value) if value else None
                        else:
                            p[key] = value
                    subscriptions.update(token, Preferences(**p))
                    content = "<p>Your preferences have been saved.</p>"
            else:
                content = f'<form method="post"><input type="hidden" name="token" value="{html.escape(token, quote=True)}">'
                if purpose == "manage":
                    for key, value in subscriber["preferences"].items():
                        label = key.replace("_", " ").capitalize()
                        value = (
                            ", ".join(value)
                            if isinstance(value, list)
                            else ""
                            if value is None
                            else str(value)
                        )
                        if key.startswith("preferred_"):
                            label += " (comma separated)"
                        if key == "remote_preference":
                            label += " (any, remote, onsite, hybrid)"
                        if key == "minimum_salary":
                            label += " (annual; verified structured amounts only)"
                        content += f'<label>{html.escape(label)}<input name="{key}" value="{html.escape(value, quote=True)}"></label>'
                else:
                    content += (
                        "<p>Confirm this action to "
                        + (
                            "activate your job alerts."
                            if purpose == "verify"
                            else "stop your job alerts."
                        )
                        + "</p>"
                    )
                content += (
                    '<button type="submit">'
                    + {
                        "manage": "Save preferences",
                        "verify": "Confirm subscription",
                        "unsubscribe": "Unsubscribe",
                    }[purpose]
                    + "</button></form>"
                )
            start_response("200 OK", headers)
            return [
                page(
                    {
                        "verify": "Confirm job alerts",
                        "manage": "Your preferences",
                        "unsubscribe": "Unsubscribe",
                    }[purpose],
                    content,
                ).encode()
            ]
        except AuthorizationError:
            start_response("403 Forbidden", headers)
            return [
                page(
                    "Link unavailable", "This link is invalid, expired, or revoked."
                ).encode()
            ]
        except (ValueError, ValidationError, KeyError):
            start_response("400 Bad Request", headers)
            return [
                page(
                    "Unable to save",
                    "Check your inputs, timezone, and time (HH:MM), or try again after a short wait.",
                ).encode()
            ]
        except Exception:
            start_response("503 Service Unavailable", headers)
            return [
                page("Temporarily unavailable", "Please try again shortly.").encode()
            ]

    return app


def page(title, content):
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)} · Job Finder</title>
<style>body{{background:#101a2d;color:#e8eef6;font:16px system-ui;margin:0;padding:32px 16px}}main{{max-width:600px;margin:auto;background:#18253b;padding:32px;border-radius:16px}}h1{{font-size:28px}}label{{display:block;margin:16px 0;font-size:14px}}input{{display:block;width:100%;box-sizing:border-box;margin-top:6px;padding:12px;border:1px solid #42516a;border-radius:6px;background:#101a2d;color:white}}button{{border:0;border-radius:6px;background:#5eead4;color:#102523;font-weight:700;padding:14px 20px;cursor:pointer}}a{{color:#5eead4}}</style></head><body><main><small>AI JOB FINDER</small><h1>{html.escape(title)}</h1>{content}</main></body></html>"""
