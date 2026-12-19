"""One bounded, deterministic catalog. No model request or registry mutation.

UTF-8 byte length is a conservative token estimate for byte-based tokenizers,
not the provider's exact billable token count. Names/body are outside this budget.
"""
import re


MIN_DESCRIPTION_TOKENS = 20


def description_tokens(text):
    return len(text.encode("utf-8", errors="replace"))


def shorten_description(text, budget):
    if description_tokens(text) <= budget:
        return text
    suffix = "…"
    available = budget - description_tokens(suffix)
    if available <= 0:
        return ""
    prefix = text.encode("utf-8", errors="replace")[:available].decode("utf-8", errors="ignore")
    # Prefer a reasonably close sentence/word boundary without losing most text.
    boundaries = list(re.finditer(r"[\s。；;.!?！？]", prefix))
    if boundaries and boundaries[-1].end() >= len(prefix) * .7:
        prefix = prefix[:boundaries[-1].end()]
    return prefix.rstrip() + suffix if prefix.strip() else ""


def build_skill_catalog(skills, context_window, recommended_names=(), loaded_names=()):
    budget = max(0, int(context_window) // 100)
    # Only automatically invocable skills may appear as executable choices.
    available = [s for s in skills if not s.disable_model_invocation]
    by_name = {s.name: s for s in available}
    preferred = list(dict.fromkeys(n for n in recommended_names if n in by_name))
    order = preferred + [s.name for s in available if s.name not in preferred]
    descriptions = [by_name[n].description.strip() for n in order]
    costs = [description_tokens(d) for d in descriptions]
    total = sum(costs)
    mode = "full"
    if total > budget:
        quotas = [cost * budget // total for cost in costs]
        if any(quota < min(cost, MIN_DESCRIPTION_TOKENS) for cost, quota in zip(costs, quotas)):
            descriptions = [""] * len(order)
            mode = "names_only"
        else:
            descriptions = [shorten_description(d, q) for d, q in zip(descriptions, quotas)]
            mode = "proportional"
            if sum(map(description_tokens, descriptions)) > budget or any(c and not d for c, d in zip(costs, descriptions)):
                descriptions = [""] * len(order)
                mode = "names_only"
    loaded = set(loaded_names)
    lines = [f"- /{name}" + (" [已加载]" if name in loaded else "") +
             (f": {desc}" if desc else "") for name, desc in zip(order, descriptions)]
    return {
        "text": "\n## Available Skills\n" + "\n".join(lines) if lines else "",
        "mode": mode, "description_budget": budget,
        "original_description_tokens": total,
        "final_description_tokens": sum(map(description_tokens, descriptions)),
        "ordered_names": order, "counter": "utf8_bytes_conservative",
    }
