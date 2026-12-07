"""
Decision-model client: asks typed questions about the conversation and returns calibrated answers.

It must never hold up a call: every request has a hard deadline, and after repeated failures a circuit
breaker skips the model for a cool-down period. A None result means "no decision"; callers fall back to
safe defaults.
"""
from __future__ import annotations

import asyncio
import logging
import os
import ssl
import time
from dataclasses import dataclass
from typing import Any, Protocol

import certifi
import httpx
from openinference.semconv.trace import OpenInferenceSpanKindValues, SpanAttributes
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

# httpcore trace events (name after its "connection." / "http11." / "http2." prefix) → marker on the Clef span
_TRACE_MARKERS = {
    "connect_tcp.complete": "tcp connected",
    "start_tls.complete": "tls done",
    "send_request_body.complete": "request sent",
    "receive_response_headers.complete": "response headers received",
}


def _tls_context() -> ssl.SSLContext:
    """Certificate checking for decision-model requests, without Python 3.13+'s extra strict X.509 checks.
    Zscaler TLS inspection re-signs api.typesafe.ai with an intermediate CA whose Basic Constraints aren't
    marked critical, which only the strict checks reject. The chain and hostname are still verified.
    Trusts SSL_CERT_FILE if set (a bundle that includes the Zscaler root), otherwise certifi, as httpx does.
    Temporary: to be replaced by the OS trust store (truststore)."""
    ctx = ssl.create_default_context(cafile=os.environ.get("SSL_CERT_FILE") or certifi.where())
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return ctx


def _set_outcome(outcome: str) -> None:
    """Record on the current span (the turn) what the turn got: answered | late | error | cutoff | off."""
    trace.get_current_span().set_attribute("decision.outcome", outcome)


@dataclass(frozen=True)
class Question:
    id: str
    kind: str  # "yes_no" | "choice" | "score"
    text: str
    options: tuple[str, ...] = ()
    descriptions: tuple[str, ...] = ()  # choice only: one per option, sent as its criterion; empty → the option name


@dataclass(frozen=True)
class Answer:
    value: Any  # bool for yes_no, an option for choice, a float level (0 = lowest) for score
    p: float    # calibrated probability of `value`


class DecisionClient(Protocol):
    async def ask(self, state: dict[str, Any], questions: list[Question]) -> dict[str, Answer] | None: ...

    def warm(self) -> None: ...


_WARM_UP_STATE = {"note": "connection warm-up at call start"}
_WARM_UP_QUESTIONS = [Question("warm_up", "yes_no", "Is this a connection warm-up request?")]


class NullClient:
    """No decision model: every rule that needs one uses its default."""

    def warm(self) -> None:
        pass

    async def ask(self, state: dict[str, Any], questions: list[Question]) -> dict[str, Answer] | None:
        _set_outcome("off")
        return None


class HttpDecisionClient:
    """A decision model over HTTP (Clef on Cloudflare, or Jev on TypeSafe: same wire format), sharing one
    keep-alive connection pool across calls (a TLS handshake per request would use up most of the deadline)."""

    def __init__(self, url: str, api_key: str, model: str, deadline_ms: int, host: str,
                 failures_to_open: int = 3, cooldown_s: float = 30.0):
        self._url = url
        self._model = model
        self._host = host  # names the span: "decision · <model> (<host>)"
        self._deadline_s = deadline_ms / 1000
        self._failures_to_open = failures_to_open
        self._cooldown_s = cooldown_s
        self._failures = 0
        self._open_until = 0.0
        self._inflight: set[asyncio.Task] = set()
        # The HTTP timeout is much longer than the deadline on purpose: a late request is left to finish so its
        # connection stays open for the next turn. Cutting it off closes the connection, and the next request then
        # spends ~100 ms of its deadline on a new TLS handshake, so one miss causes the next.
        self._http = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {api_key}"},
            verify=_tls_context(),
            timeout=5.0,
            limits=httpx.Limits(max_keepalive_connections=20, keepalive_expiry=120),
        )

    def warm(self) -> None:
        """Send one small real request in the background, so the first turn finds an open connection and a
        model that has already served a request. Call it from a running event loop when the call starts.
        Its result is ignored and never counts toward the cutoff."""
        request = asyncio.ensure_future(self._post(_WARM_UP_STATE, _WARM_UP_QUESTIONS, warm_up=True))
        self._inflight.add(request)
        request.add_done_callback(self._settled)

    async def ask(self, state: dict[str, Any], questions: list[Question]) -> dict[str, Answer] | None:
        if time.monotonic() < self._open_until:
            _set_outcome("cutoff")
            return None
        request = asyncio.ensure_future(self._post(state, questions))  # copies the context, so its span nests under the turn
        self._inflight.add(request)  # keeps a reference until it finishes, even after the deadline
        request.add_done_callback(self._settled)
        try:
            answers = await asyncio.wait_for(asyncio.shield(request), self._deadline_s)
        except Exception as exc:  # timeout, network, HTTP or shape error: all mean "no decision"
            _set_outcome("late" if isinstance(exc, asyncio.TimeoutError) else "error")
            self._failures += 1
            if self._failures >= self._failures_to_open:
                self._open_until = time.monotonic() + self._cooldown_s
                self._failures = 0
                logger.warning("decision model disabled for %.0fs after repeated failures", self._cooldown_s)
            logger.info("decision model gave no answer: %s", type(exc).__name__)
            return None
        _set_outcome("answered")
        self._failures = 0
        return answers

    async def _post(self, state: dict[str, Any], questions: list[Question], warm_up: bool = False) -> dict[str, Answer]:
        """One decision-model request, traced from send to finish. The span stays open past the deadline, so a late
        request shows its real length on the timeline. A warm-up has no deadline."""
        deadline_ms = self._deadline_s * 1000
        span = tracer.start_span("decision · warm-up" if warm_up else f"decision · {self._model} ({self._host})", attributes={
            SpanAttributes.OPENINFERENCE_SPAN_KIND: OpenInferenceSpanKindValues.UNKNOWN.value,
            "decision.connection": "reused",
            **({} if warm_up else {"decision.deadline_ms": deadline_ms}),
        })

        async def on_trace(name: str, info: dict[str, Any]) -> None:
            if name == "connection.connect_tcp.started":
                span.set_attribute("decision.connection", "new")
            marker = _TRACE_MARKERS.get(name.split(".", 1)[-1])
            if marker:
                span.add_event(marker)

        start = time.monotonic()
        try:
            resp = await self._http.post(self._url, json=_to_request(self._model, state, questions),
                                         extensions={"trace": on_trace})
            span.set_attribute("http.status_code", resp.status_code)
            resp.raise_for_status()
            body = resp.json()
            version = body.get("model") or (body.get("result") or {}).get("model")
            if isinstance(version, str):  # the version that answered (Jev: "jev-latest" resolves to e.g. "jev-1.14.0")
                span.set_attribute("decision.model_version", version)
            answers = _from_response(body, questions)
            span.add_event("response complete")
            span.set_status(Status(StatusCode.OK))
        except Exception as exc:
            span.set_attribute("decision.error", type(exc).__name__)
            span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            if warm_up:
                logger.info("decision model warm-up failed: %s", type(exc).__name__)
            raise
        finally:
            elapsed_ms = (time.monotonic() - start) * 1000
            span.set_attribute("decision.request_ms", round(elapsed_ms, 1))
            if not warm_up:
                span.set_attributes({
                    "decision.late": elapsed_ms > deadline_ms,
                    "decision.over_deadline_ms": round(max(0.0, elapsed_ms - deadline_ms), 1),
                })
            span.end()
        if warm_up:
            logger.info("decision model warmed up: %.0f ms", elapsed_ms)
        elif elapsed_ms > deadline_ms:
            logger.info("decision model answered late: %.0f ms (deadline %.0f ms)", elapsed_ms, deadline_ms)
        return answers

    def _settled(self, request: asyncio.Task) -> None:
        self._inflight.discard(request)
        if not request.cancelled():
            request.exception()  # marks a late failure as handled; it was already counted when the deadline passed


# ── wire format ─────────────────────────────────────────────────────────────
# Workers AI @cf/cloudflare/clef-flash (developers.cloudflare.com/workers-ai/models/clef-flash/) and TypeSafe Jev
# (docs.typesafe.ai/introduction/quickstart) use the same format; only Workers AI wraps it in "result".
# Nothing else depends on it.

def _to_question(q: Question) -> dict[str, Any]:
    if q.kind == "yes_no":
        return {"type": "noul", "instructions": q.text}
    if q.kind == "choice":  # criteria: option -> description
        descriptions = q.descriptions or tuple(o.replace("_", " ") for o in q.options)
        return {"type": "choice", "instructions": q.text, "criteria": dict(zip(q.options, descriptions))}
    return {"type": "score", "instructions": q.text, "criteria": list(q.options)}  # levels, lowest first


def _to_request(model: str, state: dict[str, Any], questions: list[Question]) -> dict[str, Any]:
    return {"model": model, "state": state, "questions": {q.id: _to_question(q) for q in questions}}


def _to_answer(raw: dict[str, Any]) -> Answer:
    if raw["type"] == "noul":  # P(yes); report whichever side is likelier, with its probability
        p_yes = float(raw["noul"])
        return Answer(value=p_yes >= 0.5, p=max(p_yes, 1 - p_yes))
    if raw["type"] == "choice":
        return Answer(value=raw["choice"], p=float(raw["probabilities"][raw["choice"]]))
    return Answer(value=float(raw["score"]), p=float(raw["confidence"]))


def _from_response(body: dict[str, Any], questions: list[Question]) -> dict[str, Answer]:
    raw = body.get("result", body)["answers"]  # the REST API wraps the model output in "result"
    return {q.id: _to_answer(raw[q.id]) for q in questions if q.id in raw}


_HOSTS = {"clef": "cloudflare", "jev": "typesafe"}


def build_client(provider: str, url: str = "", api_key: str = "", model: str = "", deadline_ms: int = 120) -> DecisionClient:
    if provider in _HOSTS:
        if not url:
            raise ValueError(f"decision_provider={provider} needs a URL")
        return HttpDecisionClient(url, api_key, model, deadline_ms, host=_HOSTS[provider])
    return NullClient()
