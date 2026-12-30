"""Resolve overlapping OpenAI and Messages counters without inferring cost from model names."""
from .usage_ledger import add, count, subtract

MODES = ("auto", "inclusive", "separate", "read_included")


def project(u, dialect, mode, m, paths, issues):
    def read(field, *aliases):
        values = []
        for path in aliases:
            value = u
            for key in path.split("."):
                if not isinstance(value, dict) or key not in value:
                    value = None
                    break
                value = value[key]
            if value is not None:
                if count(value) is None:
                    issues.append(field + "_invalid")
                    return None
                if not values:
                    paths[field] = path
                values.append(value)
        if len(set(values)) > 1:
            issues.append(field + "_conflict")
            return None
        return values[0] if values else None

    raw = read("input", "prompt_tokens", "input_tokens", "inputTokens")
    output = m["output"] = read("output", "completion_tokens", "output_tokens", "outputTokens")
    total = m["total"] = read("total", "total_tokens", "totalTokens")
    hits = read("cache_read", "prompt_tokens_details.cached_tokens", "input_tokens_details.cached_tokens",
                "prompt_cache_hit_tokens", "cached_input_tokens", "cachedInputTokens", "cache_read_input_tokens")
    writes = read("cache_write", "prompt_tokens_details.cache_write_tokens", "input_tokens_details.cache_write_tokens",
                  "cache_creation_input_tokens")
    m["reasoning"] = read("reasoning", "completion_tokens_details.reasoning_tokens",
                          "output_tokens_details.reasoning_tokens", "reasoning_output_tokens", "reasoningOutputTokens")
    miss = read("cache_miss", "prompt_cache_miss_tokens")
    for parent, short, long in (("cache_creation", "ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"),
                                ("prompt_tokens_details.cache_write_tokens_details", "ttl_30m_tokens", "ttl_12h_tokens"),
                                ("input_tokens_details.cache_write_tokens_details", "ttl_30m_tokens", "ttl_12h_tokens")):
        parts = [read(key, parent + "." + key) for key in (short, long)]
        if any(v is not None for v in parts) and writes is not None and sum(v or 0 for v in parts) != writes:
            issues.append("ttl_conflict")
            break

    # Prompt and nested OpenAI counters include cache. Top-level Messages aliases
    # on a relay may include reads, both buckets, or neither. A matching independent
    # total is stronger evidence than field names. Never choose by hit rate.
    top = "cache_read_input_tokens" in u or "cache_creation_input_tokens" in u
    nested = "prompt_tokens" in u or "input_tokens_details" in u or "prompt_tokens_details" in u
    if mode not in MODES:
        issues.append("input_mode_invalid")
        mode = "auto"
    if mode == "auto":
        if not top:
            mode = "separate" if dialect == "anthropic_messages" else "inclusive"
        elif raw is not None and total is not None and output is not None:
            target = subtract(total, output)
            choices = {"inclusive": raw, "separate": add(raw, hits, writes),
                       "read_included": add(raw, writes)}
            mode = next((k for k, v in choices.items() if v is not None and v == target), "unknown")
            if mode == "unknown":
                issues.append("input_total_conflict")
        elif nested or dialect == "anthropic_messages":
            mode = "inclusive" if nested else "separate"
        elif hits is not None and writes is not None and raw is not None:
            if hits > raw or (not hits and writes > raw) or not (hits or writes):
                mode = "separate"
            else:
                # Multiple non-negative partitions fit. No guessed totals or price.
                issues.append("input_ambiguous")
                mode = "unknown"
        else:
            mode = "unknown"
    if mode == "separate":
        m["input"] = add(raw, hits, writes)
        m["ordinary_input"] = raw
        paths["input"] = "derived:input_tokens+cache_read_input_tokens+cache_creation_input_tokens"
    elif mode == "read_included":
        m["input"] = add(raw, writes)
        m["ordinary_input"] = subtract(raw, hits)
        paths["input"] = "derived:input_tokens+cache_creation_input_tokens"
        if raw is not None and hits is not None and raw < hits:
            issues.append("cache_partition_conflict")
    elif mode == "inclusive":
        m["input"] = raw
        m["ordinary_input"] = subtract(raw, hits, writes)
    paths["input_mode"] = mode
    m["cache_read"], m["cache_write"] = hits, writes
    if miss is not None and hits is not None and m["input"] is not None and add(hits, miss) != m["input"]:
        issues.append("cache_partition_conflict")
        m["cache_read"] = m["ordinary_input"] = None
    else:
        m["cache_miss"] = miss if miss is not None else subtract(m["input"], hits)
        if miss is None and m["cache_miss"] is not None:
            paths["cache_miss"] = "derived:input-cache_read"
    if raw == 0 and (hits or 0) == 0 and (writes or 0) == 0:
        issues.append("empty_input")
    if mode == "unknown" or "input_invalid" in issues or "input_conflict" in issues:
        m["total"] = None
