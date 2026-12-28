"""Explicit LLM provider config, cost preflight, and budget-enforced calls for Mode Q."""

from __future__ import annotations

import math
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeGuard

from mnemoseed_local.eval.benchmarks.errors import BenchmarkError

_KEY_REF = re.compile(r"^env:[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class Price:
    input_per_mtok: float
    output_per_mtok: float

    def cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        return (prompt_tokens * self.input_per_mtok + completion_tokens * self.output_per_mtok) / 1_000_000.0

    def to_dict(self) -> dict[str, float]:
        return {"input": self.input_per_mtok, "output": self.output_per_mtok}


def parse_price(spec: str | None, *, label: str) -> Price:
    if spec is None or not str(spec).strip():
        raise BenchmarkError(f"{label} price is required: cost cannot be estimated (fail closed)")
    parts = str(spec).split(":")
    if len(parts) != 2:
        raise BenchmarkError(f"{label} price must be 'input:output' USD per million tokens")
    values: list[float] = []
    for raw in parts:
        try:
            value = float(raw)
        except ValueError as exc:
            raise BenchmarkError(f"{label} price must be numeric") from exc
        if not math.isfinite(value) or value < 0.0:
            raise BenchmarkError(f"{label} price must be a finite non-negative number")
        values.append(value)
    return Price(input_per_mtok=values[0], output_per_mtok=values[1])


def validate_key_ref(key_ref: str | None) -> str:
    if key_ref is None or not key_ref.strip():
        raise BenchmarkError("explicit api_key_ref is required (format env:NAME)")
    if not _KEY_REF.fullmatch(key_ref):
        raise BenchmarkError(
            "api_key_ref must be an indirection reference 'env:NAME', never a raw credential"
        )
    return key_ref


def resolve_api_key(key_ref: str) -> str:
    validated = validate_key_ref(key_ref)
    name = validated.split(":", 1)[1]
    value = os.environ.get(name)
    if value is None or not value.strip():
        raise BenchmarkError(
            f"api key reference {validated} is not set in the environment; "
            "refusing implicit provider or env fallback"
        )
    return value


@dataclass(frozen=True)
class LlmCall:
    purpose: str
    model: str
    messages: tuple[dict[str, str], ...]
    temperature: float
    max_tokens: int
    seed: int

    def prompt_text(self) -> str:
        return "\n".join(message["content"] for message in self.messages)


@dataclass(frozen=True)
class LlmResponse:
    text: str
    prompt_tokens: int
    completion_tokens: int


class LlmClient(Protocol):
    def complete(self, call: LlmCall) -> LlmResponse: ...


class HttpLlmClient:
    """Minimal explicit OpenAI-compatible client; never used without injected fail-closed config."""

    def __init__(self, *, base_url: str, api_key: str, timeout: float = 60.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def complete(self, call: LlmCall) -> LlmResponse:
        import httpx

        payload = {
            "model": call.model,
            "messages": [dict(message) for message in call.messages],
            "temperature": call.temperature,
            "max_tokens": call.max_tokens,
            "seed": call.seed,
        }
        try:
            response = httpx.post(
                f"{self.base_url}/chat/completions",
                json=payload,
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=self.timeout,
            )
            response.raise_for_status()
            body = response.json()
        except Exception as exc:
            raise BenchmarkError(f"LLM provider call failed: {exc}") from exc
        try:
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise BenchmarkError("LLM response is missing choices[0].message.content") from exc
        if not isinstance(content, str):
            raise BenchmarkError("LLM response content must be a string")
        usage = body.get("usage")
        if not isinstance(usage, dict):
            raise BenchmarkError("LLM response is missing token usage; cannot meter spend")
        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")
        if not _is_token_count(prompt_tokens) or not _is_token_count(completion_tokens):
            raise BenchmarkError("LLM response token usage is missing or invalid")
        return LlmResponse(
            text=content,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )


def _is_token_count(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


PER_MESSAGE_OVERHEAD_TOKENS = 16
PROMPT_OVERHEAD_TOKENS = 16
# Preflight assumption for generated answers; the per-call pre-charge bounds
# the actual judge prompt before spending.
COMPLETION_UTF8_BYTES_BOUND_PER_TOKEN = 4


def completion_utf8_bytes_reserve(max_tokens: int) -> int:
    """Preflight UTF-8 byte reserve for an answer later embedded in a judge prompt.

    Assumes each completion token decodes to at most
    COMPLETION_UTF8_BYTES_BOUND_PER_TOKEN UTF-8 bytes; a larger token text can
    exceed this estimate, and the per-call guard still fails closed.
    """
    return max_tokens * COMPLETION_UTF8_BYTES_BOUND_PER_TOKEN


def prompt_token_upper_bound(messages: Sequence[Mapping[str, str]]) -> int:
    total = PROMPT_OVERHEAD_TOKENS
    for message in messages:
        content = str(message.get("content", ""))
        role = str(message.get("role", ""))
        total += len(content.encode("utf-8")) + len(role.encode("utf-8")) + PER_MESSAGE_OVERHEAD_TOKENS
    return total


def planned_call_cost(config: RoleConfig, input_tokens_upper_bound: int) -> float:
    return config.price.cost(input_tokens_upper_bound, config.max_tokens)


def worst_call_cost(config: RoleConfig, messages: Sequence[Mapping[str, str]]) -> float:
    return planned_call_cost(config, prompt_token_upper_bound(messages))


@dataclass(frozen=True)
class RoleConfig:
    role: str
    provider: str
    base_url: str
    model: str
    api_key_ref: str
    temperature: float
    max_tokens: int
    price: Price
    prompt_identity: Mapping[str, Any]
    seed: int

    def identity_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "base_url": self.base_url,
            "model": self.model,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "seed": self.seed,
            "key_ref": self.api_key_ref,
            "key_ref_kind": "env",
            "prompt": dict(self.prompt_identity),
        }


@dataclass
class CallRuntime:
    answerer: RoleConfig
    judge: RoleConfig
    clients: Mapping[str, LlmClient]
    max_budget: float
    spent_cost: float = 0.0
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    per_purpose_calls: dict[str, int] = field(default_factory=lambda: {"answerer": 0, "judge": 0})

    def _config(self, role: str) -> RoleConfig:
        if role == "answerer":
            return self.answerer
        if role == "judge":
            return self.judge
        raise BenchmarkError(f"unknown LLM role: {role}")

    def call(self, role: str, messages: Sequence[Mapping[str, str]]) -> tuple[LlmResponse, float]:
        config = self._config(role)
        client = self.clients.get(role)
        if client is None:
            raise BenchmarkError(f"no explicit LLM client configured for role {role}")
        frozen = tuple(dict(message) for message in messages)
        call = LlmCall(
            purpose=role,
            model=config.model,
            messages=frozen,
            temperature=config.temperature,
            max_tokens=config.max_tokens,
            seed=config.seed,
        )
        worst_case = worst_call_cost(config, frozen)
        remaining = self.max_budget - self.spent_cost
        if remaining + 1e-9 < worst_case:
            raise BenchmarkError(
                f"max_budget exceeded before {role} LLM call: spent={self.spent_cost:.6f} "
                f"worst_case={worst_case:.6f} remaining={remaining:.6f} "
                f"max_budget={self.max_budget:.6f}"
            )
        started = time.perf_counter()
        response = client.complete(call)
        latency_ms = (time.perf_counter() - started) * 1000.0
        if not isinstance(response.text, str):
            raise BenchmarkError("LLM response text must be a string")
        if not _is_token_count(response.prompt_tokens) or not _is_token_count(response.completion_tokens):
            raise BenchmarkError("LLM response token usage is missing or invalid; cannot meter spend")
        cost = config.price.cost(response.prompt_tokens, response.completion_tokens)
        self.spent_cost += cost
        self.calls += 1
        self.prompt_tokens += response.prompt_tokens
        self.completion_tokens += response.completion_tokens
        self.per_purpose_calls[role] = self.per_purpose_calls.get(role, 0) + 1
        if self.spent_cost > self.max_budget + 1e-9:
            raise BenchmarkError(
                f"max_budget exceeded by {role} LLM call: spent={self.spent_cost:.6f} "
                f"max_budget={self.max_budget:.6f}"
            )
        return response, latency_ms


def preflight_report(
    *,
    estimated_cost_usd: float,
    max_budget_usd: float,
    approver: str,
    answerer_model: str,
    judge_model: str,
    planned_calls: int,
) -> dict[str, Any]:
    return {
        "event": "qa_preflight",
        "estimated_cost_usd": estimated_cost_usd,
        "max_budget_usd": max_budget_usd,
        "approver": approver,
        "answerer_model": answerer_model,
        "judge_model": judge_model,
        "planned_calls": planned_calls,
    }
