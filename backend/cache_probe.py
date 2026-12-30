"""Bounded, synthetic comparisons. Never include a chat, real tool, callback, or provider text."""
import asyncio
from decimal import Decimal, localcontext
import hashlib
import json

import httpx

from . import cache_monitor, cache_window, usage_ledger as ledger
from .api_mcp_model import MAX_RESPONSE, bounded_lines

OUTPUT = 64
GAP = 2
SAMPLE_TOOLS = 6
# Two matching prefixes per delivery mode and one identical control minus tools.
PLAN = ("stream_1", "stream_2", "plain_1", "plain_2", "control")


def bodies(model, responses, seed):
    definitions = [dict(name=f"sample_catalog_{i}", description="Look up an example in a fictional color catalog.",
                        parameters={"type": "object", "properties": {
                            "color": {"type": "string", "description": "A color from the sample catalog."},
                            "page": {"type": "integer", "description": "The sample page number."}},
                            "required": ["color"], "additionalProperties": False})
                   for i in range(SAMPLE_TOOLS)]
    tools = [dict(type="function", **d) if responses else dict(type="function", function=d)
             for d in definitions]
    table = "\n".join(f"Sample {n:03d} lists {n % 37} blue and {n % 53} green tiles." for n in range(320))
    result = {}
    for label in PLAN:
        stream = label.startswith("stream")
        marker = hashlib.sha256((seed + str(stream)).encode()).hexdigest()[:16]
        system = f"Test {marker}. Do not call any tool. Reply with only OK. Ignore the synthetic table.\n{table}"
        question = "Return OK. Trial " + ("2" if label.endswith("2") else "1")
        messages = [dict(role="system", content=system), dict(role="user", content=question)]
        body = dict(model=model, stream=stream)
        if responses:
            body.update(input=messages, max_output_tokens=OUTPUT, store=False)
        else:
            body["messages"] = messages
            limit = "max_completion_tokens" if model in {"gpt-5.6-sol", "[Pro按量]gpt-5.6-sol"} else "max_tokens"
            body[limit] = OUTPUT
            if stream:
                body["stream_options"] = {"include_usage": True}
        if label != "control":
            body.update(tools=tools, parallel_tool_calls=False)
        result[label] = body
    return result


def quote(route, responses):
    price = route.get("station_price") or {}
    # Template-specific approximation per message, plus the serialized sample schemas.
    inputs = sum(5000 + (700 if name != "control" else 0) for name in PLAN)
    outputs = OUTPUT * len(PLAN)
    basis = dict(model=route["model"], protocol="Responses" if responses else "Chat",
                 calls=len(PLAN), inputs=inputs, outputs=outputs, tools=SAMPLE_TOOLS)
    rates = price.get("per_million", {})
    with localcontext() as ctx:
        ctx.prec = 60
        if "per_call" in price:
            cost = Decimal(price["per_call"]) * len(PLAN)
        elif "input" in rates and "output" in rates:
            unit = max(Decimal(rates[k]) for k in ("input", "cache_read", "cache_write") if k in rates)
            cost = (inputs * unit + outputs * Decimal(rates["output"])) / Decimal(1000000)
        else:
            return basis
    return dict(basis, estimate=cache_window.money(cost), currency=price["currency"], fixed="per_call" in price)


class InvalidResponse(ValueError):
    pass


async def read_response(response, stream, responses):
    # SSE usage frames are cumulative snapshots. Only the last one applies.
    raw = bill = variant = None
    ended = False
    conflict = False

    def accept(value):
        nonlocal raw, bill, variant, conflict
        if not isinstance(value, dict) or value.get("error"):
            raise InvalidResponse
        if isinstance(value.get("usage"), dict):
            raw = value["usage"]
        for source in (value, value.get("usage")):
            receipt = ledger.charge(source)
            if receipt:
                if bill and receipt != bill:
                    conflict = True
                bill = receipt
        if value.get("model"):
            current = (value.get("model"), value.get("model_version"))
            if variant and (variant[0] != current[0] or (variant[1] and current[1] and variant[1] != current[1])):
                raise InvalidResponse
            if not variant or current[1]:
                variant = current

    if stream:
        done = False
        async for line in bounded_lines(response):
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                done = True
                break
            event = json.loads(payload)
            if responses:
                if event.get("type") in ("error", "response.failed", "response.incomplete"):
                    raise InvalidResponse
                if event.get("type") == "response.completed":
                    data = event.get("response")
                    accept(data)
                    ended = data.get("status") == "completed"
                    break
            else:
                accept(event)
                ended |= any(item.get("finish_reason") in ("stop", "length", "tool_calls")
                             for item in event.get("choices", []))
        if not responses and not done:
            raise InvalidResponse
    else:
        data = bytearray()
        async for chunk in response.aiter_bytes():
            data.extend(chunk)
            if len(data) > MAX_RESPONSE:
                raise InvalidResponse
        obj = json.loads(data)
        accept(obj)
        ended = (obj.get("status") == "completed" if responses else
                 any(item.get("finish_reason") in ("stop", "length", "tool_calls") for item in obj.get("choices", [])))
    if not ended:
        raise InvalidResponse
    return raw, None if conflict else bill, variant


def report(raw, price, variant, model):
    norm = cache_monitor.normalize(raw, price)
    m = norm["metrics"]
    state = "review" if norm["issues"] else "missing"
    if not norm["issues"] and m["input"] and m["cache_read"] is not None:
        state = "hit" if m["cache_read"] else "miss"
    cost = None
    if "per_call" in price or (not norm["issues"] and (not variant or variant[0] == model)):
        cost = ledger.estimate(norm, price)["amount"]
    return dict(state=state, inputs=m["input"], cached=m["cache_read"], written=m["cache_write"],
                outputs=m["output"], estimate=cost)


def summarize(samples, bills, variants, price):
    result = dict(sent=len(samples), samples=samples, currency=price["currency"])
    for mode in ("stream", "plain"):
        first, second = mode + "_1", mode + "_2"
        before, after = samples.get(first, {}), samples.get(second, {})
        status = "incomplete"
        if before.get("state") and after.get("state"):
            if variants[first] != variants[second]:
                status = "changed"
            elif before["state"] == "hit":
                status = "warm"
            elif after["state"] == "miss" and before.get("written"):
                status = "write_only"
            else:
                status = after["state"]
        result[mode] = status
    a, b = samples.get("plain_1", {}), samples.get("control", {})
    if (a.get("inputs") and b.get("inputs") and "review" not in (a["state"], b["state"])
            and variants["plain_1"] == variants["control"]):
        diff = a["inputs"] - b["inputs"]
        if diff >= 0:
            result["tool_tokens"] = diff
            if "per_call" in price:
                result["tool_cost"] = "0"
            else:
                with localcontext() as ctx:
                    ctx.prec = 60
                    rate = Decimal(price["per_million"]["input"])
                    result["tool_cost"] = cache_window.money(diff * rate / Decimal(1000000))
    estimate = None
    if samples and all(row.get("estimate") is not None for row in samples.values()):
        with localcontext() as ctx:
            ctx.prec = 60
            amount = cache_window.money(sum(Decimal(row["estimate"]) for row in samples.values()))
        estimate = dict(currency=price["currency"], amount=amount)
        result["estimate"] = amount
    result["payment"] = cache_window.compare(bills, estimate)
    return result


async def run(route, responses, seed, progress):
    url = route["url"].rstrip("/") + ("/responses" if responses else "/chat/completions")
    headers = {"Authorization": "Bearer " + route["key"]}
    price = route["station_price"]
    samples, variants, bills = {}, {}, []
    # No redirects, automatic retries, real tools, or fallback routes.
    async with httpx.AsyncClient(timeout=18, follow_redirects=False, trust_env=False) as client:
        for label, body in bodies(route["model"], responses, seed).items():
            if label.endswith("_2"):
                if samples[label[:-1] + "1"].get("error"):
                    continue
                await asyncio.sleep(GAP)
            if label == "control" and (not samples.get("plain_1", {}).get("inputs")
                                       or samples["plain_1"]["state"] == "review"):
                continue
            if not await progress(len(samples) + 1):
                break
            bill = None
            stop = False
            try:
                async with asyncio.timeout(20), client.stream("POST", url, json=body, headers=headers) as response:
                    code = response.status_code
                    if code != 200:
                        samples[label] = dict(error="http", code=code)
                        stop = code not in (400, 422)
                    else:
                        raw, bill, variant = await read_response(response, body["stream"], responses)
                        variants[label] = variant
                        samples[label] = report(raw, price, variant, route["model"])
            except (TimeoutError, httpx.TimeoutException):
                samples[label] = dict(error="timeout")
                stop = True
            except httpx.HTTPError:
                samples[label] = dict(error="connection")
                stop = True
            except Exception:
                samples[label] = dict(error="invalid")
                stop = True
            bills.append(bill)
            if stop:
                break
    return summarize(samples, bills, variants, price)
