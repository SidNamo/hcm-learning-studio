"""HCM 학습 엔진 1.0.0: 그래프 탐색 + 전방 추론(semi-naive) + 길이 2 규칙 유도."""
from hcm_common.engine import Engine


class EngineV1_0(Engine):
    version = "1.0.0"
    capabilities = ["graph_path", "unit_convert", "datalog_forward", "arith", "linear_solve", "identity", "capability_call", "rule_induction"]
    default_options = {"join_order": "greedy", "mine_len": 2, "compose_depth": 0}
