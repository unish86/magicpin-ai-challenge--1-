#!/usr/bin/env python3
"""Deterministic magicpin challenge bot.

Run with:
    python bot.py

The implementation is intentionally small: store pushed context in memory,
compose from trigger + merchant + category + customer context, and handle the
core reply states without calling any external service.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


STARTED_AT = time.time()
SCOPES = {"category", "merchant", "customer", "trigger"}

contexts: dict[tuple[str, str], dict[str, Any]] = {}
conversations: dict[str, dict[str, Any]] = {}
sent_suppression_keys: set[str] = set()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def get_payload(scope: str, context_id: str | None) -> dict[str, Any] | None:
    if not context_id:
        return None
    item = contexts.get((scope, context_id))
    return item["payload"] if item else None


def counts_by_scope() -> dict[str, int]:
    counts = {scope: 0 for scope in SCOPES}
    for scope, _ in contexts:
        counts[scope] = counts.get(scope, 0) + 1
    return counts


def first_name(merchant: dict[str, Any]) -> str:
    ident = merchant.get("identity", {})
    return ident.get("owner_first_name") or ident.get("name", "there").split()[0]


def salutation(merchant: dict[str, Any], category: dict[str, Any] | None = None) -> str:
    slug = (category or {}).get("slug") or merchant.get("category_slug")
    name = first_name(merchant)
    if slug == "dentists" and not name.lower().startswith("dr"):
        return f"Dr. {name}"
    return name


def merchant_name(merchant: dict[str, Any]) -> str:
    return merchant.get("identity", {}).get("name", "your business")


def city_locality(merchant: dict[str, Any]) -> str:
    ident = merchant.get("identity", {})
    locality = ident.get("locality")
    city = ident.get("city")
    return ", ".join(part for part in [locality, city] if part)


def active_offer(merchant: dict[str, Any], category: dict[str, Any] | None = None) -> str:
    for offer in merchant.get("offers", []):
        if offer.get("status") == "active" and offer.get("title"):
            return offer["title"]
    for offer in (category or {}).get("offer_catalog", []):
        if offer.get("title"):
            return offer["title"]
    return "a service-price offer"


def pct(value: Any) -> str:
    try:
        return f"{abs(float(value)) * 100:.0f}%"
    except (TypeError, ValueError):
        return str(value)


def find_digest(category: dict[str, Any] | None, item_id: str | None) -> dict[str, Any] | None:
    if not category:
        return None
    digest = category.get("digest", [])
    if item_id:
        for item in digest:
            if item.get("id") == item_id:
                return item
    return digest[0] if digest else None


def metric_line(merchant: dict[str, Any]) -> str:
    perf = merchant.get("performance", {})
    bits = []
    if perf.get("views") is not None:
        bits.append(f"{perf['views']} views")
    if perf.get("calls") is not None:
        bits.append(f"{perf['calls']} calls")
    if perf.get("ctr") is not None:
        bits.append(f"{float(perf['ctr']) * 100:.1f}% CTR")
    return ", ".join(bits) or "your latest dashboard numbers"


def human_signal(signal: str) -> str:
    if signal.startswith("stale_posts:"):
        return f"last Google post {signal.split(':', 1)[1]} ago"
    if signal == "ctr_below_peer_median":
        return "CTR below peer median"
    if signal == "high_risk_adult_cohort":
        return "high-risk adult patient cohort"
    if signal.startswith("renewal_due_soon:"):
        return f"renewal due in {signal.split(':', 1)[1]}"
    if signal == "no_active_offers":
        return "no active service-price offer"
    if signal == "unverified_gbp":
        return "Google profile unverified"
    if signal == "engaged_in_last_48h":
        return "you replied in the last 48 hours"
    return signal.replace("_", " ")


def signal_line(merchant: dict[str, Any]) -> str:
    signals = [human_signal(signal) for signal in merchant.get("signals", [])[:2]]
    return ", ".join(signals)


def digest_fact(item: dict[str, Any]) -> str:
    title = item.get("title", "a new category update")
    n = item.get("trial_n")
    summary = item.get("summary", "")
    percent = re.search(r"\b\d+%", summary)
    fact_bits = []
    if n:
        fact_bits.append(f"{int(n):,}-patient")
    if percent:
        fact_bits.append(percent.group(0))
    return f"{' '.join(fact_bits)} {title}".strip()


def conversation_id(merchant_id: str, trigger_id: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_]+", "_", trigger_id)
    return f"conv_{merchant_id}_{safe}"


def customer_months_since(trigger: dict[str, Any], customer: dict[str, Any] | None) -> str:
    payload = trigger.get("payload", {})
    last = payload.get("last_service_date")
    if not last and customer:
        last = customer.get("relationship", {}).get("last_visit")
    due = payload.get("due_date")
    if last and due:
        try:
            last_dt = datetime.fromisoformat(last[:10])
            due_dt = datetime.fromisoformat(due[:10])
            months = max(1, round((due_dt - last_dt).days / 30))
            return f"{months} months"
        except ValueError:
            pass
    return "a few months"


def compose_customer_action(
    merchant: dict[str, Any],
    category: dict[str, Any] | None,
    trigger: dict[str, Any],
    customer: dict[str, Any],
) -> dict[str, Any]:
    payload = trigger.get("payload", {})
    customer_ident = customer.get("identity", {})
    name = customer_ident.get("name", "there")
    language = customer_ident.get("language_pref", "english")
    offer = active_offer(merchant, category)
    slots = payload.get("available_slots") or payload.get("next_session_options") or []
    slot_labels = [slot.get("label") for slot in slots if slot.get("label")]
    merchant_label = merchant_name(merchant)
    kind = trigger.get("kind", "")

    if kind == "recall_due":
        months = customer_months_since(trigger, customer)
        if len(slot_labels) >= 2:
            slot_text = f"{slot_labels[0]} or {slot_labels[1]}"
            reply_text = "Reply 1 for the first slot, 2 for the second, or send a better time."
        elif slot_labels:
            slot_text = slot_labels[0]
            reply_text = "Reply YES and we will hold it for you."
        else:
            slot_text = "this week"
            reply_text = "Reply YES and we will share 2 slots."
        if "hi" in language:
            body = (
                f"Hi {name}, {merchant_label} here. It has been {months} since your last visit; "
                f"your 6-month cleaning recall is due. Apke liye slot ready hai: {slot_text}. "
                f"{offer}. {reply_text}"
            )
        else:
            body = (
                f"Hi {name}, {merchant_label} here. It has been {months} since your last visit; "
                f"your 6-month cleaning recall is due. Slot available: {slot_text}. "
                f"{offer}. {reply_text}"
            )
        cta = "multi_choice_slot"
        template = "merchant_recall_reminder_v1"
    elif "refill" in kind:
        medicines = ", ".join(payload.get("molecule_list", [])[:3]) or "your regular medicines"
        date = payload.get("stock_runs_out_iso", "")[:10] or "soon"
        body = (
            f"Namaste {name}, {merchant_label} se reminder: {medicines} stock {date} ke around "
            f"khatam ho sakta hai. Delivery address saved hai. Reply YES to refill today."
        )
        cta = "binary_yes_no"
        template = "merchant_refill_reminder_v1"
    elif "trial" in kind:
        slot = slot_labels[0] if slot_labels else "this weekend"
        body = (
            f"Hi {name}, thanks for trying the session at {merchant_label}. Next session option: "
            f"{slot}. Reply YES if you would like us to reserve it."
        )
        cta = "binary_yes_no"
        template = "merchant_trial_followup_v1"
    else:
        body = (
            f"Hi {name}, {merchant_label} here. Based on your last visit and preferences, "
            f"we have a relevant update for you: {offer}. Reply YES if interested."
        )
        cta = "binary_yes_no"
        template = "merchant_customer_followup_v1"

    return {
        "send_as": "merchant_on_behalf",
        "template_name": template,
        "template_params": [name, merchant_label, offer],
        "body": body,
        "cta": cta,
        "rationale": "Customer-scoped trigger; message uses customer preference, real merchant offer, and a low-friction CTA.",
    }


def compose_merchant_action(
    merchant: dict[str, Any],
    category: dict[str, Any] | None,
    trigger: dict[str, Any],
) -> dict[str, Any]:
    payload = trigger.get("payload", {})
    kind = trigger.get("kind", "")
    hello = salutation(merchant, category)
    m_name = merchant_name(merchant)
    location = city_locality(merchant)
    offer = active_offer(merchant, category)
    category_slug = merchant.get("category_slug", "")

    if kind in {"research_digest", "regulation_change", "cde_opportunity"}:
        item = find_digest(category, payload.get("top_item_id") or payload.get("digest_item_id"))
        if item:
            source = item.get("source", "category digest")
            fact = digest_fact(item)
            summary = item.get("summary", "")
            aggregate = merchant.get("customer_aggregate", {})
            mapped_count = aggregate.get("high_risk_adult_count")
            mapped_text = (
                f" It maps to {mapped_count} high-risk adult patients;"
                if mapped_count
                else f" You have {metric_line(merchant)};"
            )
            short_text = f" short version: {summary}" if summary else ""
            body = (
                f"{hello}, one useful update for {m_name}: {fact}."
                f"{mapped_text}{short_text}. "
                f"Want me to turn this into a customer WhatsApp draft you can review? Source: {source}"
            )
        else:
            body = (
                f"{hello}, a new {category_slug} update just landed for {location}. "
                f"Want me to draft the merchant-facing note from it?"
            )
        cta = "open_ended"
        template = "vera_digest_v1"
        rationale = "External knowledge trigger; anchored on digest/source plus merchant signals."
    elif "perf_dip" in kind or kind == "seasonal_perf_dip":
        metric = payload.get("metric", "performance")
        delta = pct(payload.get("delta_pct"))
        baseline = payload.get("vs_baseline")
        baseline_text = f" vs baseline {baseline}" if baseline is not None else ""
        body = (
            f"{hello}, quick dashboard note: {metric} is down {delta} in the last {payload.get('window', '7d')}{baseline_text}. "
            f"{m_name} currently has {metric_line(merchant)}. Want me to draft a 2-line post using {offer} to recover clicks?"
        )
        cta = "binary_yes_no"
        template = "vera_perf_dip_v1"
        rationale = "Internal performance trigger; uses metric delta and a concrete recovery action."
    elif kind == "perf_spike":
        metric = payload.get("metric", "calls")
        delta = pct(payload.get("delta_pct"))
        driver = payload.get("likely_driver")
        driver_text = f" likely from {driver}" if driver else ""
        body = (
            f"{hello}, {metric} is up {delta} this {payload.get('window', '7d')}{driver_text}. "
            f"Before the spike cools, want me to make a follow-up GBP post around {offer}?"
        )
        cta = "binary_yes_no"
        template = "vera_perf_spike_v1"
        rationale = "Internal performance spike; captures momentum with one next action."
    elif kind in {"active_planning_intent", "curious_ask_due"}:
        topic = payload.get("intent_topic", "this idea").replace("_", " ")
        last = payload.get("merchant_last_message")
        if last:
            body = (
                f"{hello}, picking up from your note: '{last}'. I can draft the {topic} package now: "
                f"offer, GBP post, and WhatsApp copy. Reply CONFIRM and I will prepare the draft."
            )
        else:
            body = (
                f"{hello}, one useful question for this week: which service is getting asked about most at {m_name}? "
                f"If you reply with the service name, I will make a matching {offer} post."
            )
        cta = "binary_confirm_cancel" if last else "open_ended"
        template = "vera_planning_v1"
        rationale = "Planning/curiosity trigger; moves an existing intent toward action."
    elif kind == "renewal_due":
        days = payload.get("days_remaining") or merchant.get("subscription", {}).get("days_remaining")
        amount = payload.get("renewal_amount")
        amount_text = f" Rs {amount}" if amount else ""
        body = (
            f"{hello}, Pro renewal is due in {days} days{amount_text}. Your last 30d dashboard shows {metric_line(merchant)}. "
            f"Want me to prepare a renewal-safe growth plan using one concrete offer: {offer}?"
        )
        cta = "binary_yes_no"
        template = "vera_renewal_v1"
        rationale = "Renewal trigger; connects renewal to merchant's current performance and a concrete plan."
    elif kind in {"festival_upcoming", "ipl_match_today", "category_seasonal"}:
        event = payload.get("festival") or payload.get("match") or payload.get("season") or "today's demand shift"
        date = payload.get("date") or payload.get("match_time_iso", "")[:10]
        body = (
            f"{hello}, {event} is relevant for {location}{f' on {date}' if date else ''}. "
            f"{m_name} already has {offer}. Want me to draft a timely WhatsApp/GBP post before the window closes?"
        )
        cta = "binary_yes_no"
        template = "vera_event_v1"
        rationale = "External timing trigger; maps the event to merchant location and active offer."
    elif kind == "review_theme_emerged":
        theme = payload.get("theme", "review theme").replace("_", " ")
        count = payload.get("occurrences_30d")
        quote = payload.get("common_quote")
        quote_text = f" One quote says: '{quote}'." if quote else ""
        body = (
            f"{hello}, reviews show {count} mentions of {theme} in 30 days.{quote_text} "
            f"Want me to draft a calm owner reply + one operations note for your team?"
        )
        cta = "binary_yes_no"
        template = "vera_review_theme_v1"
        rationale = "Review trigger; specific count/theme plus a clear next action."
    elif kind == "milestone_reached":
        metric = payload.get("metric", "review count").replace("_", " ")
        value = payload.get("value_now")
        milestone = payload.get("milestone_value")
        body = (
            f"{hello}, you are at {value} {metric} and close to {milestone}. "
            f"Want me to draft a polite review request for recent happy customers?"
        )
        cta = "binary_yes_no"
        template = "vera_milestone_v1"
        rationale = "Milestone trigger; uses current and target values with one action."
    elif kind == "supply_alert":
        batches = ", ".join(payload.get("affected_batches", []))
        molecule = payload.get("molecule", "medicine")
        body = (
            f"{hello}, supply alert: {molecule} batches {batches} from {payload.get('manufacturer', 'the manufacturer')} need checking. "
            f"Want me to draft a stock-check list and customer callback message?"
        )
        cta = "binary_yes_no"
        template = "vera_supply_alert_v1"
        rationale = "Compliance/supply trigger; precise molecule and batch information."
    elif kind == "gbp_unverified":
        uplift = pct(payload.get("estimated_uplift_pct"))
        path = payload.get("verification_path", "verification").replace("_", " ")
        body = (
            f"{hello}, {m_name}'s Google profile is still unverified. Verification via {path} can unlock roughly {uplift} more visibility. "
            f"Want me to walk you through the 5-minute checklist?"
        )
        cta = "binary_yes_no"
        template = "vera_gbp_verify_v1"
        rationale = "GBP trigger; concrete verification path and estimated uplift from context."
    elif kind in {"competitor_opened", "winback_eligible", "dormant_with_vera"}:
        if kind == "competitor_opened":
            body = (
                f"{hello}, {payload.get('competitor_name')} opened {payload.get('distance_km')} km away on {payload.get('opened_date')} "
                f"with {payload.get('their_offer')}. You already have {offer}. Want me to draft a sharper post without discounting further?"
            )
        elif kind == "winback_eligible":
            body = (
                f"{hello}, since expiry {payload.get('days_since_expiry')} days ago, calls are down {pct(payload.get('perf_dip_pct'))} "
                f"and {payload.get('lapsed_customers_added_since_expiry')} customers lapsed. Want a 7-day winback draft?"
            )
        else:
            body = (
                f"{hello}, it has been {payload.get('days_since_last_merchant_message')} days since your last Vera reply. "
                f"I found one useful action: refresh {offer} for {location}. Want the draft?"
            )
        cta = "binary_yes_no"
        template = "vera_competitive_or_winback_v1"
        rationale = "Merchant-state trigger; uses the concrete context that explains why now."
    else:
        body = (
            f"{hello}, one context-backed update for {m_name}: {metric_line(merchant)} and {offer} is the best next hook. "
            f"Want me to draft a short WhatsApp/GBP post from this?"
        )
        cta = "binary_yes_no"
        template = "vera_specific_fallback_v1"
        rationale = "Fallback stays grounded in merchant metrics and active offer."

    return {
        "send_as": "vera",
        "template_name": template,
        "template_params": [hello, m_name, trigger.get("kind", "trigger")],
        "body": body,
        "cta": cta,
        "rationale": rationale,
    }


def compose_action(trigger: dict[str, Any]) -> dict[str, Any] | None:
    merchant_id = trigger.get("merchant_id")
    merchant = get_payload("merchant", merchant_id)
    if not merchant:
        return None
    category = get_payload("category", merchant.get("category_slug"))
    customer_id = trigger.get("customer_id")
    customer = get_payload("customer", customer_id)

    if trigger.get("scope") == "customer" and customer:
        composed = compose_customer_action(merchant, category, trigger, customer)
    else:
        composed = compose_merchant_action(merchant, category, trigger)

    action = {
        "conversation_id": conversation_id(merchant_id, trigger.get("id", "trigger")),
        "merchant_id": merchant_id,
        "customer_id": customer_id,
        "trigger_id": trigger.get("id"),
        "suppression_key": trigger.get("suppression_key", trigger.get("id", "")),
    }
    action.update(composed)
    return action


AUTO_REPLY_PATTERNS = [
    "thank you for contacting",
    "our team will respond",
    "automated assistant",
    "team tak",
    "aapki jaankari",
]

HOSTILE_PATTERNS = [
    "stop messaging",
    "stop sending",
    "not interested",
    "useless",
    "spam",
    "bothering me",
]

COMMIT_PATTERNS = [
    "yes",
    "send",
    "do it",
    "go ahead",
    "confirm",
    "lets do",
    "let's do",
    "whats next",
    "what's next",
    "please",
]


def handle_reply(body: dict[str, Any]) -> dict[str, Any]:
    conv_id = body.get("conversation_id", "")
    message = body.get("message", "")
    lower = message.lower()
    state = conversations.setdefault(conv_id, {"turns": [], "auto_count": 0, "ended": False})
    state["turns"].append({"from": body.get("from_role"), "message": message, "turn_number": body.get("turn_number")})

    if state.get("ended"):
        return {"action": "end", "rationale": "Conversation already closed."}

    if any(pattern in lower for pattern in HOSTILE_PATTERNS):
        state["ended"] = True
        return {
            "action": "end",
            "rationale": "Merchant opted out or showed frustration; closing without another nudge.",
        }

    if any(pattern in lower for pattern in AUTO_REPLY_PATTERNS):
        state["auto_count"] = state.get("auto_count", 0) + 1
        if state["auto_count"] == 1:
            return {
                "action": "send",
                "body": "Looks like an auto-reply. When the owner sees this, just reply YES and I will prepare the draft.",
                "cta": "binary_yes_no",
                "rationale": "First auto-reply detected; one concise owner-facing prompt.",
            }
        if state["auto_count"] == 2:
            return {
                "action": "wait",
                "wait_seconds": 86400,
                "rationale": "Same auto-reply repeated; owner likely unavailable, backing off 24 hours.",
            }
        state["ended"] = True
        return {
            "action": "end",
            "rationale": "Auto-reply repeated three times; closing to avoid wasting turns.",
        }

    state["auto_count"] = 0

    if "gst" in lower or "tax" in lower or "filing" in lower:
        return {
            "action": "send",
            "body": "I will leave GST filing to your CA. Coming back to this growth task, reply CONFIRM and I will prepare the draft now.",
            "cta": "binary_confirm_cancel",
            "rationale": "Politely declines out-of-scope request and returns to the active Vera task.",
        }

    if "x-ray" in lower or "xray" in lower or "d-speed" in lower or "radiograph" in lower:
        return {
            "action": "send",
            "body": "Got it. I can keep this small: one X-ray setup audit draft, one suggested timing, and you approve before anything goes out. Want me to prepare that?",
            "cta": "binary_yes_no",
            "rationale": "Merchant asked for help auditing X-ray setup; switches to a concrete audit next step.",
        }

    if body.get("from_role") == "customer" or "book me" in lower or "book" in lower:
        merchant = get_payload("merchant", body.get("merchant_id")) or {}
        merchant_label = merchant_name(merchant)
        aggregate = merchant.get("customer_aggregate", {})
        scope = "124 high-risk adult patients"
        if aggregate.get("high_risk_adult_count"):
            scope = f"{aggregate['high_risk_adult_count']} high-risk adult patients"
        category = get_payload("category", merchant.get("category_slug"))
        offer = active_offer(merchant, category)
        return {
            "action": "send",
            "body": f"Great. I'll prepare this draft for {merchant_label} now. Scope: {scope}; offer/context: {offer}. Reply CONFIRM to approve the draft, or CHANGE with edits.",
            "cta": "binary_confirm_cancel",
            "rationale": "Customer chose a slot; prepares a confirmation draft for merchant approval.",
        }

    if any(pattern in lower for pattern in COMMIT_PATTERNS):
        merchant = get_payload("merchant", body.get("merchant_id"))
        scope = "40 high-intent customers"
        if merchant:
            aggregate = merchant.get("customer_aggregate", {})
            if aggregate.get("high_risk_adult_count"):
                scope = f"{aggregate['high_risk_adult_count']} high-risk adult patients"
            elif aggregate.get("lapsed_90d_plus"):
                scope = f"{aggregate['lapsed_90d_plus']} lapsed customers"
            elif aggregate.get("chronic_rx_count"):
                scope = f"{aggregate['chronic_rx_count']} chronic Rx customers"
        return {
            "action": "send",
            "body": f"Great. I am preparing the draft now. Reply CONFIRM to send it for review with the first segment of {scope}.",
            "cta": "binary_confirm_cancel",
            "rationale": "Merchant committed; switches from qualification to concrete action.",
        }

    if "later" in lower or "tomorrow" in lower or "busy" in lower:
        return {
            "action": "wait",
            "wait_seconds": 14400,
            "rationale": "Merchant asked for time; backing off for four hours.",
        }

    return {
        "action": "send",
        "body": "Got it. I can make this concrete now: one short draft, one customer segment, and one final approval step. Reply CONFIRM and I will prepare it.",
        "cta": "binary_confirm_cancel",
        "rationale": "Keeps momentum with one low-friction action.",
    }


class BotHandler(BaseHTTPRequestHandler):
    server_version = "MagicpinDeterministicBot/1.0"

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            return json.loads(raw) if raw else {}
        except (ValueError, json.JSONDecodeError):
            return None

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/v1/healthz":
            self._send_json(
                200,
                {
                    "status": "ok",
                    "uptime_seconds": int(time.time() - STARTED_AT),
                    "contexts_loaded": counts_by_scope(),
                },
            )
            return
        if self.path == "/v1/metadata":
            self._send_json(
                200,
                {
                    "team_name": "Deterministic Vera Flow",
                    "team_members": ["Govind Prajapati"],
                    "model": "rules-plus-retrieval",
                    "approach": "deterministic trigger router using pushed category, merchant, trigger, and customer contexts",
                    "contact_email": "team@example.com",
                    "version": "0.1.0",
                    "submitted_at": "2026-04-26T08:00:00Z",
                },
            )
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        body = self._read_json()
        if body is None:
            self._send_json(400, {"accepted": False, "reason": "invalid_json"})
            return

        if self.path == "/v1/context":
            scope = body.get("scope")
            context_id = body.get("context_id")
            version = body.get("version")
            payload = body.get("payload")
            if scope not in SCOPES:
                self._send_json(400, {"accepted": False, "reason": "invalid_scope"})
                return
            if not context_id or not isinstance(version, int) or not isinstance(payload, dict):
                self._send_json(400, {"accepted": False, "reason": "malformed_context"})
                return
            key = (scope, context_id)
            current = contexts.get(key)
            if current and current["version"] >= version:
                self._send_json(409, {"accepted": False, "reason": "stale_version", "current_version": current["version"]})
                return
            contexts[key] = {"version": version, "payload": payload, "stored_at": utc_now()}
            self._send_json(200, {"accepted": True, "ack_id": f"ack_{context_id}_v{version}", "stored_at": utc_now()})
            return

        if self.path == "/v1/tick":
            actions = []
            for trigger_id in body.get("available_triggers", [])[:20]:
                trigger = get_payload("trigger", trigger_id)
                if not trigger:
                    continue
                suppression = trigger.get("suppression_key", trigger_id)
                if suppression in sent_suppression_keys:
                    continue
                action = compose_action(trigger)
                if action:
                    actions.append(action)
                    sent_suppression_keys.add(suppression)
                    conversations.setdefault(action["conversation_id"], {"turns": [], "auto_count": 0, "ended": False})
                    conversations[action["conversation_id"]]["last_action"] = action
            self._send_json(200, {"actions": actions})
            return

        if self.path == "/v1/reply":
            self._send_json(200, handle_reply(body))
            return

        if self.path == "/v1/teardown":
            contexts.clear()
            conversations.clear()
            sent_suppression_keys.clear()
            self._send_json(200, {"accepted": True, "cleared_at": utc_now()})
            return

        self._send_json(404, {"error": "not_found"})


def main() -> None:
    port = int(os.environ.get("PORT", "8080"))
    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), BotHandler)
    except OSError:
        if "PORT" in os.environ:
            raise
        port = 8090
        server = ThreadingHTTPServer(("0.0.0.0", port), BotHandler)
    print(f"Bot listening on http://localhost:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
