"""Agent desks: each hired AI agent run by hand from the Command Center, with its own Artha key.

The page may only read the parts and run the actions listed in DESKS:
- every action body is rebuilt from its field rules, so nothing the browser sends reaches Artha unchecked;
- every read passes on only its listed fields, so provider errors, server details and webhook secrets in
  Artha's answers never reach the page;
- the Artha customer is always the logged-in agent's own (the key is scoped to it).
Routes Artha keeps for its own admins (deletes, settings) are deliberately not here.
"""

import re
import uuid
from urllib.parse import urlencode

from django.core.cache import cache
from django.http import JsonResponse
from django.views.decorators.http import require_GET, require_POST

from apps.agents.services.artha_client import ArthaError
from apps.agents.services.artha_keys import agent_call

from .ai_agents import _agent_or_error, _body
from .ai_pipeline import (
    READS_PER_MINUTE,
    UUID_RE,
    _action_customer,
    _artha_failure,
    _too_many,
)

PHONE_RE = re.compile(r"^\+?[0-9 ()-]{8,20}$")
WHEN_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")
THREAD_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,200}$")
MAX_CONTACTS = 500
# Reads are kept briefly per agent, so tab switches and repeat views cost Artha nothing. Any desk
# change starts a new version, so the agent sees it at once. Parts polled live are never kept.
READ_CACHE_SECONDS = 15
LIVE_PARTS = frozenset({"status"})


# Field rules: ("text", longest) · ("choice", values) · ("int", lowest, highest) · ("bool",) · ("phone",)
#              ("when",) ISO date-time · ("url",) https link · ("contacts",) a call list of {phone, name}
#              ("ids", max) a list of record ids
def _text(longest):
    return ("text", longest)


SOCIAL_PLATFORMS = ("instagram", "facebook", "youtube", "x", "linkedin")
DEAL_STAGES = (
    "lead",
    "contacted",
    "qualified",
    "proposal",
    "negotiation",
    "won",
    "lost",
)

SALES_DESK = {
    "name": "Arjun",
    "hires": ("sales", "team"),
    "reads": {
        "overview": "sales-agent/overview",
        "status": "sales-agent/discover/status",
        "searches": "sales-agent/searches",
        "companies": "sales-agent/companies",
        "prospects": "sales-agent/prospects",
        "outbox": "sales-agent/outbox",
        "conversations": "sales-agent/conversations",
        # The approved WhatsApp templates of the sales number (official Cloud API), shown on Saarthi's desk.
        "templates": "sales-agent/whatsapp/templates",
    },
    # Signals and profiles stay on Artha: the list needs only who, how to reach them and when.
    "keep": {
        "companies": ("id", "name", "phone", "website", "location", "industry", "searchId", "createdAt"),
    },
    "params": {
        "outbox": {
            "status": (
                "choice",
                ("pending_review", "approved", "sent", "failed", "rejected"),
            )
        }
    },
    "actions": {
        "stop": {"method": "POST", "path": "sales-agent/discover/stop"},
        "approve_all": {"method": "POST", "path": "sales-agent/outbox/approve-all"},
        "add": {
            "method": "POST",
            "path": "sales-agent/prospects",
            "fields": {
                "name": _text(200),
                "companyName": _text(200),
                "phone": _text(30),
                "email": _text(200),
                "notes": _text(1000),
            },
            "one_of": ("phone", "email"),
            "wrap": "prospects",
        },
        "approve": {"method": "POST", "path": "sales-agent/outbox/{id}/approve"},
        "reject": {"method": "POST", "path": "sales-agent/outbox/{id}/reject"},
        "edit": {
            "method": "PUT",
            "path": "sales-agent/outbox/{id}",
            "fields": {"body": _text(4000), "subject": _text(200)},
            "required": ("body",),
        },
        "conversation": {
            "method": "PUT",
            "path": "sales-agent/conversations/{id}/status",
            "fields": {"status": ("choice", ("open", "needs_human", "closed"))},
            "required": ("status",),
        },
        "remove": {"method": "DELETE", "path": "sales-agent/prospects/{id}"},
        # Found businesses wait until the agent picks them; only picked ones get messages.
        "start": {
            "method": "POST",
            "path": "sales-agent/prospects/start",
            "fields": {"ids": ("ids", 200)},
            "required": ("ids",),
        },
        "pick_template": {
            "method": "PUT",
            "path": "sales-agent/whatsapp/template",
            "fields": {"name": _text(512), "language": _text(10), "params": ("texts", 10, 200)},
            "required": ("name",),
        },
        "reply": {
            "method": "POST",
            "path": "sales-agent/conversations/{id}/reply",
            "fields": {"text": _text(4000)},
            "required": ("text",),
        },
        # The page sends a few leads per call, so each call ends well inside the Artha timeout.
        "send_now": {
            "method": "POST",
            "path": "sales-agent/whatsapp/send",
            "fields": {"ids": ("ids", 10), "text": _text(4000)},
            "required": ("ids",),
        },
        "import": {
            "method": "POST",
            "path": "sales-agent/prospects",
            "fields": {"prospects": ("contacts",)},
            "required": ("prospects",),
        },
    },
}

CALL_FIELDS = (
    "id", "phone", "contactName", "status", "startedAt", "durationSeconds", "summary", "outcome",
    "leadTemperature", "isVerifiedLead", "extracted", "batchId", "createdAt",
)  # fmt: skip

DESKS = {
    "sales": SALES_DESK,
    # Email is a channel of the sales agent: the same routes, shown filtered to email on the page.
    "email": {**SALES_DESK, "name": "Email"},
    "whatsapp": {
        "name": "Saarthi",
        "hires": ("whatsapp", "team"),
        "reads": {"config": "ai/config", "knowledge": "ai/knowledge"},
        "fixed_params": {"knowledge": {"limit": 100}},
        "keep": {
            "config": ("enabled", "fallbackMessage", "updatedAt"),
            "knowledge": ("id", "title", ("content", 400), "status", "updatedAt"),
        },
        "actions": {
            "teach": {
                "method": "POST",
                "path": "ai/knowledge",
                "fields": {"title": _text(200), "content": _text(20000)},
                "required": ("title", "content"),
            },
            "reteach": {
                "method": "PUT",
                "path": "ai/knowledge/{id}",
                "fields": {"title": _text(200), "content": _text(20000)},
                "required": ("content",),
            },
            "ask": {
                "method": "POST",
                "path": "ai/chat",
                "fields": {"message": _text(2000)},
                "required": ("message",),
                "keep": ("reply", "handoff", "confidence"),
            },
        },
    },
    "calling": {
        "name": "Vaani",
        "hires": ("calling", "team"),
        "reads": {
            "setup": "ai-calling/setup",
            "stats": "ai-calling/stats",
            "calls": "ai-calling/calls",
            "call": "ai-calling/calls/{id}",
            "batches": "ai-calling/batches",
        },
        "params": {
            "calls": {
                "status": (
                    "choice",
                    ("queued", "completed", "no_answer", "busy", "failed", "canceled"),
                ),
                "verified": ("choice", ("true", "false")),
                "search": _text(60),
            }
        },
        "fixed_params": {"calls": {"limit": 100}},
        # Provider errors, call ids and server details stay on our side.
        "keep": {
            "setup": ("readyForPhoneCalls",),
            "calls": CALL_FIELDS,
            "call": CALL_FIELDS + ("transcript",),
            "batches": (
                "id",
                "name",
                "status",
                "totalContacts",
                "counts",
                "verified",
                "createdAt",
            ),
        },
        "actions": {
            "call": {
                "method": "POST",
                "path": "ai-calling/calls",
                "fields": {"phone": ("phone",), "name": _text(120)},
                "required": ("phone",),
                "keep": ("id", "status"),
            },
            "cancel": {
                "method": "POST",
                "path": "ai-calling/calls/{id}/cancel",
                "keep": ("id", "status"),
            },
            "batch": {
                "method": "POST",
                "path": "ai-calling/batches",
                "fields": {
                    "name": _text(150),
                    "contacts": ("contacts",),
                    "sendWhatsapp": ("bool",),
                },
                "required": ("name", "contacts"),
                "keep": ("id", "queued", "skipped"),
            },
            "batch_action": {
                "method": "POST",
                "path": "ai-calling/batches/{id}/action",
                "fields": {"action": ("choice", ("pause", "resume", "cancel"))},
                "required": ("action",),
                "keep": ("id", "status"),
            },
        },
    },
    "crm": {
        "name": "Smriti",
        "hires": ("crm", "team"),
        "reads": {
            "metrics": "deals/metrics",
            "deals": "deals",
            "reminders": "reminders",
            "contacts": "contacts",
        },
        "params": {
            "deals": {"stage": ("choice", DEAL_STAGES), "search": _text(100)},
            "reminders": {"status": ("choice", ("open", "done"))},
            "contacts": {"search": _text(100)},
        },
        "fixed_params": {"contacts": {"limit": 100}},
        "keep": {
            "deals": (
                "id",
                "title",
                "contactName",
                "contactPhone",
                "amount",
                "stage",
                "priority",
                "notes",
                "updatedAt",
            ),
            "reminders": (
                "id",
                "title",
                "notes",
                "dueAt",
                "status",
                "dealId",
                "completedAt",
            ),
            "contacts": ("id", "name", "phone", "email", "tags", "notes", "createdAt"),
        },
        "actions": {
            "deal": {
                "method": "POST",
                "path": "deals",
                "fields": {
                    "title": _text(200),
                    "contactName": _text(200),
                    "contactPhone": ("phone",),
                    "amount": ("int", 0, 1_000_000_000),
                    "stage": ("choice", DEAL_STAGES),
                    "priority": ("choice", ("low", "medium", "high")),
                    "notes": _text(2000),
                },
                "required": ("title",),
            },
            "move": {
                "method": "PUT",
                "path": "deals/{id}",
                "fields": {"stage": ("choice", DEAL_STAGES)},
                "required": ("stage",),
            },
            "remind": {
                "method": "POST",
                "path": "reminders",
                "fields": {
                    "title": _text(200),
                    "dueAt": ("when",),
                    "notes": _text(2000),
                },
                "required": ("title", "dueAt"),
            },
            "done": {
                "method": "PUT",
                "path": "reminders/{id}",
                "fixed": {"status": "done"},
            },
        },
    },
    "social": {
        "name": "Meera",
        "hires": ("social", "team"),
        "reads": {
            "overview": "social-automation/overview",
            "posts": "social-automation/posts",
            "accounts": "platforms/connected",
            "inbox": "social-automation/inbox",
        },
        "params": {"inbox": {"platform": ("choice", ("instagram", "facebook"))}},
        "keep": {
            # The publish error is Meta's raw text: the page shows only that a post failed.
            "posts": (
                "id",
                "platform",
                "caption",
                "mediaUrl",
                "status",
                "scheduledAt",
                "publishedAt",
                "permalink",
                "createdAt",
            ),
            "inbox": (
                "accountId",
                "accountName",
                "threadId",
                "customerName",
                "lastText",
                "lastDirection",
                "lastAt",
            ),
        },
        "actions": {
            "caption": {
                "method": "POST",
                "path": "social-automation/ai/caption",
                "fields": {
                    "platform": ("choice", SOCIAL_PLATFORMS),
                    "topic": _text(1000),
                    "language": ("choice", ("English", "Hindi", "Gujarati")),
                },
                "required": ("platform", "topic"),
                "keep": ("text",),
            },
            "post": {
                "method": "POST",
                "path": "social-automation/posts",
                "fields": {
                    "platform": ("choice", SOCIAL_PLATFORMS),
                    "caption": _text(2200),
                    "mediaUrl": ("url",),
                    "mediaType": ("choice", ("IMAGE", "VIDEO")),
                    "scheduledAt": ("when",),
                    "publishNow": ("bool",),
                },
                "required": ("platform", "caption"),
                "keep": ("id", "status", "scheduledAt"),
            },
            "reply": {
                "method": "POST",
                "path": "social-automation/inbox/{id}/{thread}",
                "fields": {"text": _text(1000)},
                "required": ("text",),
                "keep": ("id",),
            },
        },
    },
}


def _contacts(value):
    if not isinstance(value, list) or not value:
        return None
    rows = []
    for row in value[:MAX_CONTACTS]:
        phone = _clean(("phone",), row.get("phone")) if isinstance(row, dict) else None
        if phone:
            name = _clean(_text(120), row.get("name"))
            rows.append({"phone": phone, **({"name": name} if name else {})})
    return rows or None


def _clean(rule, value):
    """The value under its rule, or None when it does not fit."""
    kind = rule[0]
    if kind == "bool":
        return value if isinstance(value, bool) else None
    if kind == "int":
        if isinstance(value, bool):
            return None
        try:
            return min(max(int(value), rule[1]), rule[2])
        except (TypeError, ValueError):
            return None
    if kind == "contacts":
        return _contacts(value)
    if kind == "ids":
        if not isinstance(value, list):
            return None
        ids = [v for v in value[: rule[1]] if isinstance(v, str) and UUID_RE.match(v)]
        return ids or None
    if kind == "texts":
        if not isinstance(value, list):
            return None
        return [str(v).strip()[: rule[2]] for v in value[: rule[1]] if isinstance(v, str)]
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if kind == "text":
        return value[: rule[1]]
    if kind == "choice":
        return value if value in rule[1] else None
    if kind == "phone":
        return value if PHONE_RE.match(value) else None
    if kind == "when":
        return value[:40] if WHEN_RE.match(value) else None
    if kind == "url":
        return value if value.startswith("https://") and len(value) <= 2000 else None
    return None


def clean_body(spec, data):
    """(body, error): only the action's own fields, each checked; error is a message for people."""
    body = {}
    for field, rule in spec.get("fields", {}).items():
        value = _clean(rule, data.get(field))
        if value is not None:
            body[field] = value
    missing = [f for f in spec.get("required", ()) if f not in body]
    if missing:
        return None, f"Fill in: {', '.join(missing)}."
    if spec.get("one_of") and not any(body.get(f) for f in spec["one_of"]):
        return None, f"Give a {' or an '.join(spec['one_of'])}."
    if spec.get("wrap"):
        body = {spec["wrap"]: [body]}
    return {**body, **spec.get("fixed", {})}, None


def _pick(row, fields):
    out = {}
    for field in fields:
        name, longest = field if isinstance(field, tuple) else (field, None)
        if isinstance(row, dict) and name in row:
            value = row[name]
            out[name] = value[:longest] if longest and isinstance(value, str) else value
    return out


def keep_fields(data, fields):
    """Only the listed fields of an answer: one object, a list of them, or {items, total}."""
    if not fields:
        return data
    if isinstance(data, list):
        return [_pick(row, fields) for row in data]
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return {
            "items": [_pick(row, fields) for row in data["items"]],
            "total": data.get("total"),
        }
    return _pick(data, fields)


def _version_key(agent):
    return f"artha:desk-version:{agent.pk}"


def _read_key(agent, path, params):
    version = cache.get(_version_key(agent), "")
    return f"artha:desk:{agent.pk}:{version}:{path}?{urlencode(sorted((params or {}).items()))}"


def _call(agent, desk, method, path, params=None, json=None, keep=None, cache_key=None):
    try:
        data = agent_call(agent, desk["hires"], method, path, params=params, json=json)
    except LookupError:
        return JsonResponse(
            {"success": False, "message": f"Add {desk['name']} to your team first."},
            status=400,
        )
    except ArthaError as exc:
        if exc.status == 404:
            return _not_found()
        return _artha_failure(exc, f"desk {method} {path.split('/')[0]}")
    data = keep_fields(data, keep)
    if cache_key:
        cache.set(cache_key, data, READ_CACHE_SECONDS)
    return JsonResponse({"success": True, "data": data})


def _not_found():
    return JsonResponse({"success": False, "message": "Not found."}, status=404)


def _fill_path(path, data):
    """The path with its {id} and {thread} filled from data, or None when one does not fit."""
    if "{id}" in path:
        item = str(data.get("id") or "").lower()
        if not UUID_RE.match(item):
            return None
        path = path.replace("{id}", item)
    if "{thread}" in path:
        thread = str(data.get("thread") or "")
        if not THREAD_RE.match(thread):
            return None
        path = path.replace("{thread}", thread)
    return path


@require_GET
def desk_data(request, name, part):
    """One part of an agent's desk, read live with that agent's own key."""
    agent, error = _agent_or_error(request)
    if error:
        return error
    desk = DESKS.get(name)
    if not desk or part not in desk["reads"]:
        return _not_found()
    path = _fill_path(desk["reads"][part], request.GET)
    if not path:
        return _not_found()
    limited = _too_many(agent, "reads", READS_PER_MINUTE)
    if limited:
        return limited
    params = dict(desk.get("fixed_params", {}).get(part, {}))
    for key, rule in desk.get("params", {}).get(part, {}).items():
        value = _clean(rule, request.GET.get(key))
        if value is not None:
            params[key] = value
    params = params or None
    cache_key = None if part in LIVE_PARTS else _read_key(agent, path, params)
    if cache_key:
        kept = cache.get(cache_key)
        if kept is not None:
            return JsonResponse({"success": True, "data": kept})
    keep = desk.get("keep", {}).get(part)
    return _call(agent, desk, "GET", path, params=params, keep=keep, cache_key=cache_key)


@require_POST
def desk_action(request, name, action):
    """One change on an agent's desk: only listed actions, each with a cleaned body."""
    agent, _customer_id, error = _action_customer(request)
    if error:
        return error
    desk = DESKS.get(name)
    spec = desk and desk["actions"].get(action)
    if not spec:
        return JsonResponse(
            {"success": False, "message": "Unknown action."}, status=400
        )
    data = _body(request)
    path = _fill_path(spec["path"], data)
    if not path:
        return _not_found()
    body = None
    if "fields" in spec or "fixed" in spec:
        body, problem = clean_body(spec, data)
        if problem:
            return JsonResponse({"success": False, "message": problem}, status=400)
    response = _call(agent, desk, spec["method"], path, json=body, keep=spec.get("keep"))
    # Even a refused change may have half-applied on Artha's side: show fresh data either way.
    cache.set(_version_key(agent), uuid.uuid4().hex, 86400)
    return response
