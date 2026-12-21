"""A SIMULATED Anthropic SDK object: the only client the harness can use in this phase.

`SimulatedSDK` has the two members the Director's client touches, `with_options(...)` and `messages.create(...)`. It
makes no network call and reads no key. It answers from the request itself: it parses the user message (the Director's
own JSON), picks a design from the catalogue in it, and returns a response object shaped like the SDK's (`content`,
`stop_reason`, `usage`, `_request_id`). A `script` ({call number: kind}) makes chosen calls fail in the ways the real API
can: truncation, refusal, missing usage, malformed reply, HTTP 400/429/529, a timeout. Token counts are an estimate from
the request size and carry no information about the real API.

`AuditedSDK` wraps any SDK object (the simulated one, or the real one built by live.py) and checks every
request against the production parameters BEFORE it is passed on: a request that differs is not sent and is recorded as
a violation, so no setting can drift silently (model, effort, max_tokens, timeout, retries, extra fields).
"""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

KINDS = ("ok", "truncated", "refusal", "missing_usage", "malformed", "bad_json", "invalid_request", "rate_limited",
         "overloaded", "timeout", "billing")
SDK_STATUS = {"invalid_request": 400, "rate_limited": 429, "overloaded": 529, "billing": 402}


def _h(*parts: object) -> int:
    return int(hashlib.sha256("|".join(map(str, parts)).encode("utf-8")).hexdigest(), 16)


def _text_block(text: str):
    return SimpleNamespace(type="text", text=text)


def choose(payload: dict, salt: str) -> dict:
    """A valid DirectorChoice dict for this request's catalogue: the same request always gets the same choice."""
    cat = payload["catalogue"]
    allowed = cat["archetypes"]
    pool = [e for e in allowed if e["fit"] != "weak"] or allowed
    entry = pool[_h(salt, "archetype") % len(pool)]
    variant = entry["variants"][_h(salt, "variant") % len(entry["variants"])]
    used = {r.get("palette") for r in payload.get("recent_designs", [])[-3:]}
    palettes = [p["id"] for p in cat["palettes"]]
    free = [p for p in palettes if p not in used] or palettes
    palette = free[_h(salt, "palette") % len(free)]
    mood = list(cat["moods_and_backgrounds"])[_h(salt, "mood") % len(cat["moods_and_backgrounds"])]
    background = cat["moods_and_backgrounds"][mood][_h(salt, "bg") % len(cat["moods_and_backgrounds"][mood])]
    flow_strip = "auto"
    return {"archetype": entry["archetype"], "variant": variant, "palette": palette, "mood": mood,
            "background": background, "intensity": cat["intensity"][0], "scale": "balanced", "title_weight": 700,
            "emphasis": cat["emphasis"][_h(salt, "emph") % len(cat["emphasis"])], "icons": "badge",
            "flow_strip": flow_strip, "try_it": "auto", "concept": "Simulated design concept",
            "rationale": "Simulated rationale: chosen from the catalogue by a stand-in, not by a model."}


class SimulatedSDK:
    """Pretends to be the Anthropic client. `script` maps a 1-based call number to a kind in KINDS (default "ok")."""

    def __init__(self, script: dict | None = None, default: str = "ok"):
        for kind in [default, *(script or {}).values()]:
            if kind not in KINDS:
                raise ValueError(f"unknown simulated kind {kind!r}; choose from {KINDS}")
        self.script, self.default = dict(script or {}), default
        self.options: list[dict] = []
        self.created: list[dict] = []
        self.messages = SimpleNamespace(create=self._create)

    def with_options(self, **kw):
        self.options.append(kw)
        return self

    def kind_for(self, call_number: int) -> str:
        return self.script.get(call_number, self.default)

    def _create(self, **kw):
        self.created.append(kw)
        n = len(self.created)
        kind = self.kind_for(n)
        request_id = "req_sim_%04d" % n
        if kind in SDK_STATUS or kind == "timeout":
            raise _sdk_error(kind, request_id)
        user = kw["messages"][0]["content"]
        payload = json.loads(user)
        text = json.dumps(choose(payload, payload["post"]["title"] + str(len(payload["recent_designs"]))))
        in_tokens = max(1, (len(kw["system"].encode()) + len(user.encode()) + len(json.dumps(kw["output_config"])) ) // 3)
        out_tokens = 160 + _h(request_id) % 140
        stop, usage, content = "end_turn", SimpleNamespace(input_tokens=in_tokens, output_tokens=out_tokens), [_text_block(text)]
        if kind == "truncated":
            stop, usage = "max_tokens", SimpleNamespace(input_tokens=in_tokens, output_tokens=kw["max_tokens"])
        elif kind == "refusal":
            stop, content = "refusal", []
        elif kind == "missing_usage":
            usage = None
        elif kind == "malformed":
            content = [_text_block(text), _text_block(text)]
        elif kind == "bad_json":
            content = [_text_block("not json at all")]
        return SimpleNamespace(content=content, stop_reason=stop, usage=usage, _request_id=request_id)


def _sdk_error(kind: str, request_id: str) -> Exception:
    """An SDK exception built from the SDK's own classes with a hand-made response (nothing is sent)."""
    import anthropic
    import httpx2

    request = httpx2.Request("POST", "https://simulated.invalid/v1/messages")  # never sent
    if kind == "timeout":
        return anthropic.APITimeoutError(request=request)
    status = SDK_STATUS[kind]
    cls = {400: anthropic.BadRequestError, 402: anthropic.APIStatusError, 429: anthropic.RateLimitError,
           529: anthropic.APIStatusError}[status]
    response = httpx2.Response(status, request=request, headers={"request-id": request_id})
    return cls("simulated error", response=response, body=None)


# ----- Request audit --------------------------------------------------------------------------------------------------

REQUEST_KEYS = {"model", "max_tokens", "system", "messages", "output_config"}


class ConfigurationDrift(Exception):
    """A request differed from the approved production parameters; it was NOT passed on."""


class AuditedSDK:
    """Checks each `with_options(...)` and `messages.create(...)` against what the experiment promised, then delegates.
    A mismatch is recorded in `violations` and raised as ConfigurationDrift: the inner SDK never sees the request."""

    def __init__(self, inner: object, *, model: str, effort: str, max_output_tokens: int, timeout_seconds: float):
        self.inner, self.model, self.effort = inner, model, effort
        self.max_output_tokens, self.timeout_seconds = max_output_tokens, timeout_seconds
        self.violations: list[str] = []
        self.audited = 0
        self._scoped_ok = False
        self._scoped: object | None = None  # what inner.with_options returned: a real client returns a COPY with the options
        self.messages = SimpleNamespace(create=self._create)

    def _fail(self, text: str):
        self.violations.append(text)
        raise ConfigurationDrift(text)

    def with_options(self, **kw):
        self._scoped_ok, self._scoped = False, None
        if set(kw) != {"max_retries", "timeout"}:
            self._fail(f"options {sorted(kw)} are not exactly max_retries and timeout")
        if kw["max_retries"] != 0 or isinstance(kw["max_retries"], bool):
            self._fail("max_retries must be 0: the harness never retries")
        timeout = kw["timeout"]
        limit = getattr(timeout, "read", timeout)
        if isinstance(limit, bool) or not isinstance(limit, (int, float)) or not 0 < limit <= self.timeout_seconds:
            self._fail("the request timeout is missing or above the approved limit")
        scoped = self.inner.with_options(**kw)
        scoped = self.inner if scoped is None else scoped  # a stand-in that scopes itself in place returns nothing
        retries = getattr(scoped, "max_retries", 0)  # a real client reports what it will actually do
        if isinstance(retries, bool) or retries != 0:
            self._fail("the scoped client would retry: its max_retries is not 0")
        self._scoped, self._scoped_ok = scoped, True
        return self

    def _create(self, **kw):
        if not self._scoped_ok:
            self._fail("a request was made without the no-retry, bounded-timeout options")
        if set(kw) != REQUEST_KEYS:
            self._fail(f"request fields {sorted(kw)} differ from {sorted(REQUEST_KEYS)}")
        if kw["model"] != self.model:
            self._fail("the model differs from the experiment's model")
        if not isinstance(kw["max_tokens"], int) or isinstance(kw["max_tokens"], bool) \
                or not 0 < kw["max_tokens"] <= self.max_output_tokens:
            self._fail("max_tokens is missing or above the approved output limit")
        cfg = kw["output_config"]
        fmt = cfg.get("format") if isinstance(cfg, dict) else None
        if not isinstance(cfg, dict) or set(cfg) != {"effort", "format"} or cfg["effort"] != self.effort \
                or not isinstance(fmt, dict) or fmt.get("type") != "json_schema" or set(fmt) != {"type", "schema"}:
            self._fail("output_config differs from {effort, json_schema format} at the experiment's effort")
        msgs = kw["messages"]
        if not (isinstance(msgs, list) and len(msgs) == 1 and set(msgs[0]) == {"role", "content"}
                and msgs[0]["role"] == "user"):
            self._fail("messages must be exactly one user message")
        scoped, self._scoped, self._scoped_ok = self._scoped, None, False  # the options apply to one request
        self.audited += 1
        return scoped.messages.create(**kw)  # the SCOPED client: a real SDK's with_options returns a copy
