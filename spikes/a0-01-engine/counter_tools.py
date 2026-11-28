"""Exact counter decoding for the loopback accounting experiment, not an Agent."""

NAMES = {f"user>>>{user}>>>traffic>>>{direction}": f"{user}_{direction}"
         for user in ("alice", "bob") for direction in ("uplink", "downlink")}


def parse_stats(response):
    if not isinstance(response, dict) or not isinstance(response.get("stat"), list):
        raise ValueError("counter response must contain stat entries")
    result = {}
    for row in response["stat"]:
        if not isinstance(row, dict) or row.get("name") not in NAMES:
            raise ValueError("unexpected measured counter")
        key = NAMES[row["name"]]
        if key in result:
            raise ValueError("duplicate counter")
        value = row.get("value", 0)  # Protobuf JSON omits an existing zero value.
        if type(value) is str and value.isascii() and value.isdigit():
            value = int(value)
        if type(value) is not int or not 0 <= value <= 2**63 - 1:
            raise ValueError("counter must be an exact nonnegative int64")
        result[key] = value
    if set(result) != set(NAMES.values()):
        raise ValueError("missing counter; absent is not zero")
    return result


def alice_stable(at_ack, samples):
    return bool(samples) and all(all(sample[key] == at_ack[key] for key in ("alice_uplink", "alice_downlink"))
               for sample in samples)
