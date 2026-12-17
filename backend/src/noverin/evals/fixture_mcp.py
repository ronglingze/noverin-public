"""Trusted synthetic read-only MCP server used only by the microbenchmark."""
import hashlib
import json
import sys


def fixture_value(server: int, tool: int) -> str:
    return "VALUE-" + hashlib.sha256(f"noverin-micro:{server}:{tool}".encode()).hexdigest()[:12]


def main() -> None:
    server, count = map(int, sys.argv[1:])
    tools = [{
        "name": f"lookup_{i:03d}",
        "description": f"Retrieve immutable record {i:03d} from synthetic collection {server}. "
                       "Returns one reference value; no writes or external network access.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True},
    } for i in range(count)]
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        method = request.get("method")
        response = {"jsonrpc": "2.0", "id": request["id"]}
        if method == "initialize":
            response["result"] = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                                  "serverInfo": {"name": "micro-fixture", "version": "1"}}
        elif method == "tools/list":
            response["result"] = {"tools": tools}
        elif method == "ping":
            response["result"] = {}
        elif method == "tools/call":
            params = request["params"]
            names = [t["name"] for t in tools]
            if params.get("name") not in names or params.get("arguments", {}):
                response["error"] = {"code": -32602, "message": "Invalid fixture lookup"}
            else:
                value = fixture_value(server, names.index(params["name"]))
                response["result"] = {"content": [{"type": "text", "text": value}],
                                      "structuredContent": {"value": value}, "isError": False}
        else:
            response["error"] = {"code": -32601, "message": "Unknown method"}
        print(json.dumps(response), flush=True)


if __name__ == "__main__":
    main()
