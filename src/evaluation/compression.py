"""Score annotated compression views, not raw-text similarity.
A view maps fact IDs to normalized values. Humans or a separate evaluator
must extract/verify those values from the actual context before scoring.
"""
from dataclasses import dataclass
import json
import math

@dataclass(frozen=True)
class KeyFact:
    value: object
    weight: float = 1
    critical: bool = False


def _same(left,right):
    # JSON distinguishes bool from int (True must not equal 1).
    return json.dumps(left,sort_keys=True,ensure_ascii=False,allow_nan=False)==json.dumps(right,sort_keys=True,ensure_ascii=False,allow_nan=False)


def evaluate_retention(reference, observed, *, threshold=90, before_tokens=None, after_tokens=None):
    if not reference:raise ValueError("Reference facts cannot be empty")
    if not 0 <= threshold <= 100:raise ValueError("Threshold must be 0..100")
    if any(not math.isfinite(f.weight) or f.weight<=0 for f in reference.values()):raise ValueError("Weights must be positive finite numbers")
    kept=[];missing=[];wrong=[]
    for key,fact in reference.items():
        if key not in observed:missing.append(key)
        elif _same(fact.value,observed[key]):kept.append(key)
        else:wrong.append(key)
    total=sum(f.weight for f in reference.values())
    score=100*sum(reference[k].weight for k in kept)/total
    critical=[k for k,f in reference.items() if f.critical]
    critical_failures=[k for k in critical if k not in kept]
    unsupported=sorted(set(observed)-set(reference))
    if (before_tokens is None)!=(after_tokens is None):raise ValueError("Supply both token counts or neither")
    saving=None
    if before_tokens is not None:
        if before_tokens<=0 or after_tokens<0:raise ValueError("Invalid token counts")
        saving=100*(1-after_tokens/before_tokens)
    return {"weighted_retention_pct":round(score,2),
        "critical_retention_pct":round(100*sum(k in kept for k in critical)/len(critical),2) if critical else None,
        "passed":score>=threshold and not critical_failures and not wrong and not unsupported,
        "kept":kept,"missing":missing,"contradicted":wrong,"critical_failures":critical_failures,
        "unsupported_claims":unsupported,"token_saving_pct":round(saving,2) if saving is not None else None,
        "threshold":threshold}
