"""Admin → Communications → What's New popup: the agent dashboard popup (apps/agents/services/whats_new.py)."""

import datetime

from django.contrib import messages
from django.shortcuts import redirect, render

from apps.admin_panel.models import AdminActivityLog
from apps.admin_panel.views.dashboard import _get_admin_from_session
from apps.agents.services import whats_new


def whats_new_settings(request):
    if not _get_admin_from_session(request):
        return redirect("admin_login")
    cfg = whats_new.get_config()
    if request.method == "POST":
        p = request.POST
        title = p.get("title", "").strip()
        items = whats_new.parse_items(p.get("items", ""))
        try:
            expires_at = datetime.datetime.fromisoformat(p.get("expires_at", ""))
        except ValueError:
            expires_at = None
        enabled = p.get("enabled") == "on"
        error = (
            "Add a title."
            if not title
            else "Add at least one feature."
            if not items
            else "Pick the date and time the popup stops showing."
            if not expires_at
            else "The stop time is already past."
            if enabled and expires_at <= datetime.datetime.now()
            else ""
        )
        if error:
            messages.error(request, error)
            cfg.update(
                enabled=enabled,
                title=title,
                items=items,
                expires_at=p.get("expires_at", ""),
            )
        else:
            whats_new.save_config(enabled, title, items, expires_at)
            AdminActivityLog.log(
                "whats_new_saved",
                "SiteSetting",
                0,
                details="on" if enabled else "off",
                request=request,
            )
            messages.success(
                request,
                "What's New popup saved."
                + (
                    " Agents see it on their next dashboard visit."
                    if enabled
                    else " It is switched off."
                ),
            )
            return redirect("admin_whats_new")
    return render(
        request,
        "admin/whats_new.html",
        {
            "cfg": cfg,
            "items_text": "\n".join(
                i["text"] + (f" | {i['url']}" if i.get("url") else "")
                for i in cfg["items"]
            ),
            "live": whats_new.live_popup() is not None,
            "max_items": whats_new.MAX_ITEMS,
        },
    )
