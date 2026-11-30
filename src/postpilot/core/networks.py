"""Networks of account channels (ADR 027), free of imports so stores can use them."""

ACCOUNT_NETWORKS = ("youtube", "tiktok")


def network_of(channel: str) -> str:
    """Return the network of an account channel, or the channel name itself."""
    prefix = channel.partition("-")[0]
    return prefix if prefix in ACCOUNT_NETWORKS else channel
