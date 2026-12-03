import pytest
import web.pinyinsearch as mod

CASES = [
    ("pys_polyphone", (1,)),
    ("pys_case_fold", (1,)),
    ("pys_highlight_map", (1,)),
    ("pys_debounce_query", (1,)),
    ("pys_stable_rank", (1,)),
    ("pys_snapshot_lock", (1,)),
    ("load_pinyinsearch", (1,)),
    ("build_pinyinsearch", (1,)),
    ("render_pinyinsearch", (1,)),
    ("validate_pinyinsearch", (1,)),
    ("metrics_pinyinsearch", (1,)),
    ("audit_pinyinsearch", (1,)),
    ("fallback_pinyinsearch", (1,)),
    ("determinism_pinyinsearch", (1,)),
    ("replay_pinyinsearch", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
