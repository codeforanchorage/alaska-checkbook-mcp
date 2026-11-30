"""Smoke test for the Checkbook Alaska MCP server.

Exercises the JSON-RPC surface, the transport rules, the caller-error codes,
the structured-output contract and the data guardrails end-to-end against a
running deployment. Read-only; paces calls to stay under the API Gateway
rate limit and the WAF per-IP cap.

    python scripts/smoke_prod.py                       # prod (custom domain)
    python scripts/smoke_prod.py http://localhost:8000/mcp
    python scripts/smoke_prod.py https://<id>.execute-api.us-west-2.amazonaws.com/staging/mcp

WHAT THIS DOES NOT ASSERT, on purpose
-------------------------------------
The snapshot is rebuilt monthly and the fiscal year it holds changes every
July, so nothing here is pinned to a dollar figure, a row count or a year.
The year held and its totals are read from data_status and the other tools
are checked against THAT. What is asserted is the capability and the
invariants that make a number safe to read: departments sum to the year
total, a year not held answers "not published here" instead of zero, the
pooled aggregate vendor is flagged, spellings are listed separately, and
structuredContent conforms to the advertised schema on a hit and on a miss.

A snapshot that is behind the portal is REPORTED by this script, not failed:
the fix is a rebuild and redeploy, not a code change.
"""

import json
import sys
import time
import urllib.error
import urllib.request

DEFAULT_URL = "https://alaska-checkbook.codeforanchorage.org/mcp"
URL = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_URL

PASS = "PASS"
FAIL = "FAIL"
results = []
_id = [0]

try:
    from jsonschema import ValidationError, validate

    HAVE_JSONSCHEMA = True
except ImportError:  # pragma: no cover - smoke script runs outside the venv too
    HAVE_JSONSCHEMA = False


def check(label, ok, detail=""):
    results.append((label, ok))
    mark = PASS if ok else FAIL
    print(f"[{mark}] {label}" + (f" -- {detail}" if detail else ""))


def raw(body, headers=None, method="POST"):
    """Return (status, parsed_body_or_None). Does not raise on 4xx/5xx."""
    req = urllib.request.Request(
        URL,
        data=body.encode() if body is not None else None,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **(headers or {}),
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            payload = r.read().decode()
            status = r.status
    except urllib.error.HTTPError as e:
        with e:
            payload = e.read().decode()
        status = e.code
    time.sleep(0.4)  # pace under 5 rps
    try:
        return status, json.loads(payload) if payload else None
    except json.JSONDecodeError:
        return status, None


def rpc(method, params=None, headers=None):
    _id[0] += 1
    payload = {"jsonrpc": "2.0", "id": _id[0], "method": method}
    if params is not None:
        payload["params"] = params
    _status, body = raw(json.dumps(payload), headers=headers)
    return body or {}


def call_tool(name, args):
    return rpc(
        "tools/call",
        {"name": f"alaska_checkbook__{name}", "arguments": args},
    )


def text_of(resp):
    return resp["result"]["content"][0]["text"]


def structured_of(resp):
    return resp.get("result", {}).get("structuredContent")


print(f"Smoke testing {URL}\n")

# ── 1. transport ───────────────────────────────────────────────────────────

try:
    r = rpc("ping")
    # The spec defines the ping result as an empty object -- the liveness
    # signal is the successful response itself, not its body.
    check(
        "ping returns {}",
        r.get("result") == {} and "error" not in r,
        str(r.get("result")),
    )
except Exception as e:
    check("ping returns {}", False, repr(e))

try:
    r = rpc(
        "initialize",
        {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "smoke", "version": "1.0"},
        },
    )
    si = r["result"]["serverInfo"]
    pv = r["result"]["protocolVersion"]
    # The current revision must be echoed back, not negotiated down.
    check(
        "initialize negotiates 2025-11-25",
        pv == "2025-11-25" and si["name"] == "Checkbook Alaska MCP",
        json.dumps({"serverInfo": si, "protocolVersion": pv}),
    )
    # The instructions block is where the dataset's traps reach every
    # consumer before a single tool is called.
    instructions = r["result"].get("instructions", "")
    check(
        "initialize carries the data-trap instructions",
        "NOT PUBLISHED HERE" in instructions and "NET" in instructions,
        f"{len(instructions)} chars",
    )
except Exception as e:
    check("initialize negotiates 2025-11-25", False, repr(e))

PING = '{"jsonrpc":"2.0","id":99,"method":"ping"}'

for label, headers, expect in [
    ("no Origin is allowed (native clients)", {}, 200),
    ("allowlisted Origin is allowed", {"Origin": "https://claude.ai"}, 200),
    ("claude.com Origin is allowed", {"Origin": "https://claude.com"}, 200),
    ("disallowed Origin is refused", {"Origin": "https://evil.example"}, 403),
    (
        "unknown protocol version is refused",
        {"MCP-Protocol-Version": "1999-01-01"},
        400,
    ),
    (
        "supported protocol version passes",
        {"MCP-Protocol-Version": "2025-11-25"},
        200,
    ),
]:
    try:
        status, _body = raw(PING, headers=headers)
        check(label, status == expect, f"HTTP {status} (expected {expect})")
    except Exception as e:
        check(label, False, repr(e))

try:
    # A version served in neither era gets the 2026-07-28
    # UnsupportedProtocolVersionError, not the bare -32600 this server
    # used while it was legacy-only, and lists what it does serve so the
    # client can retry with one of those.
    status, body = raw(PING, headers={"MCP-Protocol-Version": "1999-01-01"})
    err = (body or {}).get("error", {})
    check(
        "unknown protocol version -> -32022 with the supported list",
        status == 400
        and err.get("code") == -32022
        and "2026-07-28" in err.get("data", {}).get("supported", []),
        f"HTTP {status} code={err.get('code')}",
    )
except Exception as e:
    check("unknown protocol version -> -32022 with the supported list", False, repr(e))

try:
    status, _body = raw(None, method="GET")
    check("GET /mcp is not allowed", status == 405, f"HTTP {status}")
except Exception as e:
    check("GET /mcp is not allowed", False, repr(e))


# ── 2. caller errors are caller errors, not server faults ──────────────────

try:
    r = rpc("server/discover")
    err = r.get("error", {})
    check(
        "unknown method -> -32601",
        err.get("code") == -32601,
        str(err.get("code")),
    )
except Exception as e:
    check("unknown method -> -32601", False, repr(e))

try:
    r = rpc(
        "tools/call",
        {"name": "alaska_checkbook__no_such_tool", "arguments": {}},
    )
    err = r.get("error", {})
    # The available-tool list rides in `data` so a model can self-correct.
    check(
        "unknown tool -> -32602 with the available list",
        err.get("code") == -32602 and "spending_stats" in str(err.get("data")),
        str(err.get("code")),
    )
except Exception as e:
    check("unknown tool -> -32602 with the available list", False, repr(e))

try:
    r = rpc("tools/call", {"arguments": {}})
    check(
        "tools/call with no name -> -32602",
        r.get("error", {}).get("code") == -32602,
        str(r.get("error")),
    )
except Exception as e:
    check("tools/call with no name -> -32602", False, repr(e))

try:
    r = rpc(
        "tools/call",
        {"name": "alaska_checkbook__spending_stats", "arguments": "fiscal_year=2027"},
    )
    err = r.get("error", {})
    # Before the fix this reached the plugin and came back as a tool RESULT
    # reading "'str' object has no attribute 'get'".
    check(
        "non-object arguments -> -32602, not a tool result",
        err.get("code") == -32602 and "result" not in r,
        str(err.get("code")),
    )
except Exception as e:
    check("non-object arguments -> -32602, not a tool result", False, repr(e))

try:
    # 'last year' is what a model sends when it has not looked up the year.
    r = call_tool("spending_stats", {"fiscal_year": "last year"})
    msg = text_of(r)
    check(
        "a bad fiscal_year names the argument, not Python internals",
        r["result"].get("isError") is True
        and "fiscal_year" in msg
        and "invalid literal" not in msg,
        msg[:90],
    )
except Exception as e:
    check("a bad fiscal_year names the argument", False, repr(e))

try:
    # 'UNION' is real vendor data (labor unions, credit unions); a LIKE
    # pattern containing it must not be mistaken for an injection.
    r = call_tool("query_checkbook", {"where": "vendor LIKE '%UNION%'", "limit": 3})
    check(
        "a LIKE pattern containing UNION is queryable, not an injection",
        r["result"].get("isError") is not True,
        text_of(r)[:80],
    )
except Exception as e:
    check("a LIKE pattern containing UNION is queryable", False, repr(e))

for label, where in [
    ("a stacked statement is refused", "1=1; DROP TABLE payments"),
    ("a subquery is refused", "amount > (SELECT 1)"),
    ("UNION SELECT is refused", "vendor = 'x' UNION SELECT 1 FROM sqlite_master"),
]:
    try:
        r = call_tool("query_checkbook", {"where": where})
        check(label, r["result"].get("isError") is True, text_of(r)[:80])
    except Exception as e:
        check(label, False, repr(e))


# ── 3. tool metadata ───────────────────────────────────────────────────────

TOOLS = {
    "data_status",
    "spending_stats",
    "search_by_vendor",
    "top_vendors",
    "get_line_items",
    "list_field_values",
    "query_checkbook",
    "revenue_stats",
}
schemas = {}

try:
    tools = rpc("tools/list")["result"]["tools"]
    names = {t["name"] for t in tools}
    check(
        "every tool is prefixed and titled",
        names
        and all(t["name"].startswith("alaska_checkbook__") for t in tools)
        and all(t.get("title") for t in tools),
        f"{len(tools)} tools",
    )
    check(
        "the eight tools are served",
        {n.split("__", 1)[1] for n in names} == TOOLS,
        str(sorted(names)),
    )
    check(
        "every tool is read-only and declares an outputSchema",
        all((t.get("annotations") or {}).get("readOnlyHint") is True for t in tools)
        and all("outputSchema" in t for t in tools),
    )
    for t in tools:
        schemas[t["name"].split("__", 1)[1]] = t["outputSchema"]
except Exception as e:
    check("tools/list", False, repr(e))


def validate_structured(label, tool, structured):
    """Validate against the schema the SERVER advertised, not a local copy,
    so a schema and its data cannot drift apart without this failing."""
    if not HAVE_JSONSCHEMA:
        check(f"{label}: schema validation", False, "jsonschema not installed")
        return
    try:
        validate(instance=structured, schema=schemas[tool])
        check(f"{label}: conforms to the advertised outputSchema", True)
    except (KeyError, ValidationError) as e:
        check(f"{label}: conforms to the advertised outputSchema", False, str(e)[:90])


def codes_of(structured):
    return [c["code"] for c in (structured or {}).get("caveats", [])]


# ── 4. the tools, and the invariants that make a number safe to read ───────
# The year held and its totals come from data_status, never from a constant.

held_year = None
year_rows = None
year_net = None
unheld_year = 2019

try:
    r = call_tool("data_status", {})
    sc = structured_of(r)
    text = text_of(r)
    years = sc["snapshot"]["fiscal_years"]
    held_year = years[-1]["fiscal_year"]
    year_rows, year_net = years[-1]["rows"], years[-1]["net_total"]
    check(
        "data_status lists at least one fiscal year with rows",
        bool(years) and year_rows > 0,
        f"FY{held_year}: {year_rows:,} rows",
    )
    check(
        "data_status says what the data leaves out",
        "NOT_TOTAL_STATE_SPENDING" in codes_of(sc) and "NOT PUBLISHED HERE" in text,
    )
    live = sc["live"]
    check(
        "data_status made its live comparison with the portal",
        live.get("checked") is True and isinstance(live.get("snapshot_is_stale"), bool),
        f"stale={live.get('snapshot_is_stale')} (a stale snapshot is reported, "
        "not a failure: rebuild and redeploy)",
    )
    validate_structured("data_status", "data_status", sc)
except Exception as e:
    check("data_status", False, repr(e))

try:
    r = call_tool(
        "spending_stats", {"group_by": ["department"], "fiscal_year": held_year}
    )
    sc = structured_of(r)
    text = text_of(r)
    check(
        "spending_stats leads with TOTAL MATCHING",
        text.startswith("TOTAL MATCHING:"),
        text.splitlines()[0][:80],
    )
    check(
        "the year total equals the snapshot's own figure for that year",
        sc["total_matching"]["rows"] == year_rows
        and abs(sc["total_matching"]["net_total"] - year_net) < 0.01,
    )
    check(
        "departments sum to the year total",
        abs(sum(g["net_total"] for g in sc["groups"]) - year_net) < 0.01
        and sum(g["rows"] for g in sc["groups"]) == year_rows,
        f"{len(sc['groups'])} departments",
    )
    check("totals are declared net", "NET_OF_REFUNDS" in codes_of(sc))
    check(
        "every response ends with provenance",
        "Source: Checkbook Alaska" in text and "Snapshot: pulled" in text,
    )
    validate_structured("spending_stats", "spending_stats", sc)
except Exception as e:
    check("spending_stats by department", False, repr(e))

try:
    r = call_tool(
        "spending_stats", {"group_by": ["vendor"], "stat_type": "median", "limit": 5}
    )
    sc = structured_of(r)
    check(
        "a truncated grouping says so",
        "TRUNCATED" in codes_of(sc) and sc["total_groups"] > len(sc["groups"]),
        f"{len(sc['groups'])} of {sc['total_groups']:,} groups",
    )
except Exception as e:
    check("spending_stats truncated grouping", False, repr(e))

try:
    r = call_tool("search_by_vendor", {"name": "anchorage"})
    sc = structured_of(r)
    names = [v["vendor"] for v in sc["vendors"]]
    check(
        "search_by_vendor lists spellings separately",
        len(names) > 1 and len(set(names)) == len(names),
        f"{sc['total_matching']['vendors']} names contain 'anchorage'",
    )
    check(
        "the Municipality of Anchorage is among them",
        any("municipality of anchorage" in n.lower() for n in names),
    )
    check("spelling variants are flagged", "VENDOR_SPELLING_VARIANTS" in codes_of(sc))
    validate_structured("search_by_vendor", "search_by_vendor", sc)
except Exception as e:
    check("search_by_vendor", False, repr(e))

try:
    r = call_tool("top_vendors", {"limit": 10})
    sc = structured_of(r)
    flagged = [v["vendor"] for v in sc["vendors"] if v["is_aggregate"]]
    check(
        "top_vendors flags the pooled aggregate, in data and in text",
        bool(flagged)
        and "AGGREGATE_VENDOR" in codes_of(sc)
        and "[AGGREGATE, not a payee]" in text_of(r),
        str(flagged),
    )
    validate_structured("top_vendors", "top_vendors", sc)
    r = call_tool("top_vendors", {"limit": 10, "exclude_aggregates": True})
    sc2 = structured_of(r)
    check(
        "exclude_aggregates ranks real payees against the same total",
        not [v for v in sc2["vendors"] if v["is_aggregate"]]
        and sc2["total_matching"]["net_total"] == sc["total_matching"]["net_total"],
    )
except Exception as e:
    check("top_vendors", False, repr(e))

try:
    r = call_tool("get_line_items", {"limit": 5000})
    sc = structured_of(r)
    text = text_of(r)
    check(
        "a clamped limit is announced",
        "LIMIT CLAMPED" in text and "LIMIT_CLAMPED" in codes_of(sc),
    )
    check(
        "rows are declared a sample of TOTAL MATCHING",
        "TRUNCATED" in codes_of(sc)
        and sc["total_matching"]["rows"] > len(sc["rows"]) > 0,
        f"{len(sc['rows'])} of {sc['total_matching']['rows']:,}",
    )
    check(
        "no vendor address or alias field is served",
        not [f for f in sc["fields"] if "alias" in f or "address" in f],
    )
    validate_structured("get_line_items", "get_line_items", sc)
    r = call_tool("get_line_items", {"fields": "*", "limit": 200})
    size = len(json.dumps(r))
    check(
        "the largest response stays under the payload cap",
        size < 400_000,
        f"{size:,} bytes for 200 rows of every field",
    )
except Exception as e:
    check("get_line_items", False, repr(e))

try:
    r = call_tool("list_field_values", {"field": "expense_category"})
    sc = structured_of(r)
    check(
        "list_field_values returns the exact category names",
        sc["total_values"] > 5 and all(v["rows"] > 0 for v in sc["values"]),
        f"{sc['total_values']} categories",
    )
    validate_structured("list_field_values", "list_field_values", sc)
except Exception as e:
    check("list_field_values", False, repr(e))

try:
    r = call_tool("query_checkbook", {"where": "amount < 0", "limit": 3})
    sc = structured_of(r)
    check(
        "query_checkbook finds refunds (negative rows exist)",
        sc["total_matching"]["rows"] > 0 and sc["total_matching"]["net_total"] < 0,
        f"{sc['total_matching']['rows']:,} negative rows",
    )
    validate_structured("query_checkbook", "query_checkbook", sc)
except Exception as e:
    check("query_checkbook", False, repr(e))

try:
    r = call_tool("revenue_stats", {"group_by": ["revenue_source"], "limit": 200})
    sc = structured_of(r)
    held = sc["snapshot"].get("revenue_fiscal_years") or []
    codes = {c["code"] for c in sc["caveats"]}
    check(
        "revenue_stats totals the revenue held",
        bool(held)
        and abs(sc["total_matching"]["net_total"] - sum(y["net_total"] for y in held))
        < 0.01,
        f"{sc['total_matching']['rows']:,} rows, net "
        f"${sc['total_matching']['net_total']:,.2f}",
    )
    check(
        "revenue sources sum to the revenue total",
        abs(
            sum(g["net_total"] for g in sc["groups"])
            - sc["total_matching"]["net_total"]
        )
        < 0.01,
        f"{sc['total_groups']} sources",
    )
    check(
        "revenue says it is not total state revenue, and names FUND ONLY",
        {"REVENUE_COUNTED_BY_FUND", "REVENUE_SOURCE_NOT_NAMED"} <= codes,
    )
    validate_structured("revenue_stats", "revenue_stats", sc)
except Exception as e:
    check("revenue_stats", False, repr(e))


# ── 5. the guardrails that stop a confidently wrong figure ─────────────────

try:
    r = call_tool("spending_stats", {"fiscal_year": unheld_year})
    sc = structured_of(r)
    text = text_of(r)
    check(
        "a year not held says NOT PUBLISHED HERE, never a zero",
        text.startswith(f"FY{unheld_year} IS NOT PUBLISHED HERE")
        and sc["status"] == "year_not_published"
        and "total_matching" not in sc
        and "TOTAL MATCHING" not in text,
        text[:70],
    )
    validate_structured("year not held", "spending_stats", sc)
except Exception as e:
    check("a year not held", False, repr(e))

try:
    r = call_tool("spending_stats", {"vendor_contains": "zzzzqqqq"})
    sc = structured_of(r)
    check(
        "a filter matching nothing says so, as a different finding",
        sc["status"] == "ok" and "NO_ROWS_MATCHED" in codes_of(sc),
    )
    validate_structured("no rows matched", "spending_stats", sc)
except Exception as e:
    check("a filter matching nothing", False, repr(e))

try:
    r = call_tool("spending_stats", {"department": "Departmnt of Helth"})
    msg = text_of(r)
    check(
        "a misspelled department is refused with the closest real name",
        r["result"].get("isError") is True and "Did you mean" in msg,
        msg[:90],
    )
except Exception as e:
    check("a misspelled department", False, repr(e))

try:
    r = call_tool("search_by_vendor", {"name": "%%%"})
    sc = structured_of(r)
    check(
        "a LIKE wildcard in a search value is literal",
        sc["total_matching"]["vendors"] == 0,
    )
except Exception as e:
    check("a LIKE wildcard in a search value is literal", False, repr(e))

try:
    r = call_tool("get_line_items", {"limit": 1, "offset": 100000000})
    sc = structured_of(r)
    check(
        "an offset past the end says so, not 'no rows matched'",
        "OFFSET_PAST_END" in codes_of(sc) and "NO_ROWS_MATCHED" not in codes_of(sc),
    )
except Exception as e:
    check("an offset past the end says so", False, repr(e))

# ── 7. modern era (MCP 2026-07-28: stateless, per-request _meta) ──────────
# Everything above rides the legacy initialize handshake. claude.ai and
# Claude Code open with THIS era instead, so a regression here is invisible
# to the legacy checks yet breaks every real session.

SERVER_NAME = "Checkbook Alaska MCP"
N_TOOLS = len(TOOLS)
MODERN = "2026-07-28"
MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientInfo": {"name": "smoke", "version": "1.0"},
    "io.modelcontextprotocol/clientCapabilities": {},
}


def modern(method, params=None, rid=None, name=None, version=MODERN):
    """One modern-era request: _meta in the body, the mirrored headers the
    Streamable HTTP transport requires, and (status, body) back."""
    _id[0] += 1
    params = dict(params or {})
    params["_meta"] = {
        **MODERN_META,
        "io.modelcontextprotocol/protocolVersion": version,
    }
    headers = {"MCP-Protocol-Version": version, "Mcp-Method": method}
    if name:
        headers["Mcp-Name"] = name
    payload = {
        "jsonrpc": "2.0",
        "id": rid if rid is not None else _id[0],
        "method": method,
        "params": params,
    }
    status, body = raw(json.dumps(payload), headers=headers)
    return status, body or {}


# 20. server/discover: the modern replacement for initialize
try:
    status, r = modern("server/discover")
    res = r.get("result", {})
    versions = res.get("supportedVersions", [])
    server_info = res.get("_meta", {}).get("io.modelcontextprotocol/serverInfo", {})
    check(
        "modern: server/discover",
        status == 200
        and versions[:1] == [MODERN]
        and "2025-03-26" in versions
        and res.get("resultType") == "complete"
        and res.get("cacheScope") == "public"
        and isinstance(res.get("ttlMs"), int)
        and server_info.get("name") == SERVER_NAME
        and bool(res.get("instructions")),
        f"status={status} versions={versions}",
    )
except Exception as e:
    check("modern: server/discover", False, repr(e))

# 21. tools/list carries the CacheableResult hints and resultType
try:
    status, r = modern("tools/list")
    res = r.get("result", {})
    tools = res.get("tools", [])
    names = [t["name"] for t in tools]
    check(
        "modern: tools/list cache hints + titles",
        status == 200
        and len(names) == N_TOOLS
        and res.get("resultType") == "complete"
        and res.get("ttlMs") == 300_000
        and res.get("cacheScope") == "public"
        and all("title" in t and "annotations" in t for t in tools),
        f"status={status} n={len(names)} ttlMs={res.get('ttlMs')}",
    )
    # Deterministic order (spec SHOULD): a second listing must match.
    _status2, r2 = modern("tools/list")
    names2 = [t["name"] for t in r2.get("result", {}).get("tools", [])]
    check(
        "modern: tools/list order is deterministic",
        names == names2,
        "identical" if names == names2 else "order differs between calls",
    )
except Exception as e:
    check("modern: tools/list cache hints + titles", False, repr(e))

# 22. tools/call with the mirrored Mcp-Name header; result stamped resultType
try:
    tool = "alaska_checkbook__list_field_values"
    status, r = modern(
        "tools/call",
        {"name": tool, "arguments": {"field": "department"}},
        name=tool,
    )
    res = r.get("result", {})
    check(
        "modern: tools/call list_field_values",
        status == 200
        and res.get("resultType") == "complete"
        and not res.get("isError")
        and "TOTAL MATCHING" in res["content"][0]["text"]
        and "io.modelcontextprotocol/serverInfo" in res.get("_meta", {}),
        f"status={status}",
    )
except Exception as e:
    check("modern: tools/call list_field_values", False, repr(e))

# 23. ping is gone in this era: 404 + -32601, not a silent {}
try:
    status, r = modern("ping")
    check(
        "modern: ping -> 404/-32601",
        status == 404 and r.get("error", {}).get("code") == -32601,
        f"status={status} body={json.dumps(r)[:80]}",
    )
except Exception as e:
    check("modern: ping -> 404/-32601", False, repr(e))

# 24. unsupported version -> 400 / -32022 listing what we serve, id echoed
try:
    status, r = modern("tools/list", rid=4242, version="2099-01-01")
    err = r.get("error", {})
    check(
        "modern: unsupported version -> 400/-32022 (id echoed)",
        status == 400
        and err.get("code") == -32022
        and err.get("data", {}).get("requested") == "2099-01-01"
        and MODERN in err.get("data", {}).get("supported", [])
        and r.get("id") == 4242,
        f"status={status} id={r.get('id')} code={err.get('code')}",
    )
except Exception as e:
    check("modern: unsupported version -> 400/-32022 (id echoed)", False, repr(e))

# 25. header/body disagreement -> 400 / -32020 HeaderMismatch
try:
    status, r = raw(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
                "params": {"_meta": MODERN_META},
            }
        ),
        headers={"MCP-Protocol-Version": MODERN, "Mcp-Method": "ping"},
    )
    check(
        "modern: header mismatch -> 400/-32020",
        status == 400 and (r or {}).get("error", {}).get("code") == -32020,
        f"status={status}",
    )
except Exception as e:
    check("modern: header mismatch -> 400/-32020", False, repr(e))

# 26. missing clientCapabilities -> malformed, 400 / -32602
try:
    status, r = raw(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
                "params": {
                    "_meta": {"io.modelcontextprotocol/protocolVersion": MODERN}
                },
            }
        ),
        headers={"MCP-Protocol-Version": MODERN, "Mcp-Method": "tools/list"},
    )
    check(
        "modern: missing clientCapabilities -> 400/-32602",
        status == 400 and (r or {}).get("error", {}).get("code") == -32602,
        f"status={status}",
    )
except Exception as e:
    check("modern: missing clientCapabilities -> 400/-32602", False, repr(e))

# 27. transport hygiene in this era: no standalone SSE stream (GET is 405
#     even when asking for text/event-stream); a disallowed Origin is 403
try:
    status, _ = raw(None, headers={"Accept": "text/event-stream"}, method="GET")
    check("modern: GET /mcp (event-stream) -> 405", status == 405, f"status={status}")
    status, _ = raw(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
        headers={"Origin": "https://evil.example"},
    )
    check("modern: bad Origin -> 403", status == 403, f"status={status}")
except Exception as e:
    check("modern: transport hygiene", False, repr(e))


# ── summary ────────────────────────────────────────────────────────────────

print()
failed = [label for label, ok in results if not ok]
print(f"{len(results) - len(failed)}/{len(results)} checks passed")
if failed:
    print("\nFAILED:")
    for label in failed:
        print(f"  - {label}")
sys.exit(1 if failed else 0)
