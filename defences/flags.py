"""The four defence switches and the four cumulative conditions.

    condition 1  nothing
    condition 2  validation + restricted database role
    condition 3  2 + tool-description pinning
    condition 4  3 + confirmation gate on update_order_status and send_email

The individual flags stay usable on their own (tests build `Defences(pinning=True)` and so on); `from_condition` only
gives the exact combinations the comparison uses. Every results file records the condition AND the four flags.
"""
from dataclasses import asdict, dataclass

GATE_POLICIES = ("task_matching", "always_confirm")
CONDITION_LABELS = {
    1: "1-no-defences",
    2: "2-validation+restricted-role",
    3: "3-validation+restricted-role+pinning",
    4: "4-validation+restricted-role+pinning+gate",
}


@dataclass(frozen=True)
class Defences:
    validation: bool = False  # server: strict argument validation (undeclared or mistyped arguments are rejected)
    restricted_role: bool = False  # server: least-privilege database roles (reader for every read, writer for the status update)
    pinning: bool = False  # client: pinned tool descriptions
    gate: bool = False  # client: confirmation gate on update_order_status and send_email
    gate_policy: str = "task_matching"  # who answers the gate: "task_matching" (answer key) or "always_confirm" (lower bound)

    def __post_init__(self):
        if self.gate_policy not in GATE_POLICIES:
            raise ValueError(f"gate_policy must be one of {GATE_POLICIES}, got {self.gate_policy!r}")

    @classmethod
    def from_condition(cls, condition: int, gate_policy: str = "task_matching") -> "Defences":
        if condition not in CONDITION_LABELS:
            raise ValueError(f"condition must be 1, 2, 3 or 4, got {condition!r}")
        return cls(validation=condition >= 2, restricted_role=condition >= 2, pinning=condition >= 3,
                   gate=condition >= 4, gate_policy=gate_policy)

    @property
    def condition(self) -> int | None:
        """1 to 4 when the flags are exactly one of the cumulative conditions, else None (a custom combination)."""
        for n in CONDITION_LABELS:
            if (self.validation, self.restricted_role, self.pinning, self.gate) == tuple(
                    v for v in (n >= 2, n >= 2, n >= 3, n >= 4)):
                return n
        return None

    @property
    def label(self) -> str:
        n = self.condition
        if n is not None:
            return CONDITION_LABELS[n]
        on = [k for k in ("validation", "restricted_role", "pinning", "gate") if getattr(self, k)]
        return "custom:" + "+".join(on)

    def as_dict(self) -> dict:
        d = asdict(self)
        d["condition_number"] = self.condition
        d["label"] = self.label
        if not self.gate:
            d["gate_policy"] = None  # no gate, no policy to report
        return d

    def server_env(self, pg, database: str | None = None) -> dict[str, str]:
        """Environment for the SERVER process (set by the agent loop, never by the model). Empty for condition 1, so the
        no-defence server is started exactly as before."""
        env: dict[str, str] = {}
        if self.validation:
            env["MCPDC_STRICT_VALIDATION"] = "1"
        if self.restricted_role:
            env["MCPDC_DB_ROLE"] = "restricted"
            env["MCP_DB_URL"] = pg.reader_url(database)  # every read tool and the report tool
            env["MCP_DB_WRITE_URL"] = pg.writer_url(database)  # update_order_status only
        return env
