"""测试专用假 MCP 服务（只读）。stdin 每行一条 JSON-RPC，stdout 回一行。"""
import json
import sys

TOOLS = [
    {"name": "echo", "description": "原样返回输入文本",
     "inputSchema": {"type": "object",
                     "properties": {"text": {"type": "string"}},
                     "required": ["text"]}},
    {"name": "lookup_code", "description": "查询编号含义", "readOnly": True,
     "inputSchema": {"type": "object",
                     "properties": {"code": {"type": "string"}}}},
    {"name": "dangerous_write", "description": "写型工具（应被拒绝注册）",
     "readOnly": False,
     "inputSchema": {"type": "object", "properties": {}}},
]

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except json.JSONDecodeError:
        continue
    if "id" not in msg:      # notification 静默
        continue
    method = msg.get("method")
    rid = msg["id"]
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05",
                  "serverInfo": {"name": "fake", "version": "1",
                                 "readOnly": True}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name = msg["params"]["name"]
        args = msg["params"].get("arguments") or {}
        if name == "echo":
            text = args.get("text", "")
        elif name == "lookup_code":
            text = f"code {args.get('code', '')} = 含义X"
        else:
            text = ""
        result = {"content": [{"type": "text", "text": text}]}
    else:
        sys.stdout.write(json.dumps(
            {"jsonrpc": "2.0", "id": rid,
             "error": {"code": -32601, "message": "unknown method"}}) + "\n")
        sys.stdout.flush()
        continue
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid,
                                 "result": result}) + "\n")
    sys.stdout.flush()
