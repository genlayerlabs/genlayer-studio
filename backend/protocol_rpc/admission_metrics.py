"""GenVM admission in this JSON-RPC process, shared by all RPC methods."""

from prometheus_client import CollectorRegistry, Counter, Gauge

# Keep these collectors alive across scrapes without registering them globally.
# No method, contract, wallet or request labels are needed for scaling.
capacity = Gauge(
    "genlayer_rpc_genvm_capacity",
    "Configured concurrent GenVM calls in this RPC process.",
    registry=None,
)
in_flight = Gauge(
    "genlayer_rpc_genvm_in_flight",
    "Admitted GenVM calls currently holding an RPC execution slot.",
    registry=None,
)
rejected = Counter(
    "genlayer_rpc_genvm_rejected_total",
    "GenVM calls rejected because all RPC execution slots were occupied (-32006).",
    registry=None,
)


def register(registry: CollectorRegistry) -> None:
    for collector in (capacity, in_flight, rejected):
        registry.register(collector)
