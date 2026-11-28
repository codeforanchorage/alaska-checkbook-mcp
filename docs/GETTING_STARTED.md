# Getting Started

Get your OpenContext server running in under 10 minutes.

OpenContext uses the Model Context Protocol (MCP), which connects AI assistants to external data. Your server exposes tools that AI assistants can call to search and query your open data.

## Prerequisites

- Python 3.11+
- Terraform >= 1.0 (for deployment)
- AWS CLI configured (for deployment)

## Quick Path: Local Testing

Test the server locally before deploying.

### 1. Configure Your Plugin

This fork ships its config ready to go — copy it into place:

```bash
cp config-anchorage-checkbook.yaml config.yaml
```

That enables the one plugin this fork deploys:

```yaml
plugins:
  anchorage_checkbook:
    enabled: true
    service_url: "https://services2.arcgis.com/Ce3DhLRthdwbHlfF/arcgis/rest/services/MOA_OpenCheckbook_Hosted/FeatureServer"
    city_name: "Municipality of Anchorage"
    timeout: 20
```

`config.yaml` is gitignored; `config-anchorage-checkbook.yaml` is the tracked source of truth, and the two must stay identical (a test enforces it).

Each deployment connects to one data source — enabling a second plugin is a hard error. To serve another source, fork again. See [Architecture](ARCHITECTURE.md) for details.

### 2. Start the Local Server

```bash
pip install -r requirements-dev.txt
python scripts/local_server.py
```

The server runs at `http://localhost:8000/mcp`. Keep this terminal open.

### 3. Connect a client

A custom connector added in Claude's settings is reached from Anthropic's servers, so it cannot see `localhost`. For a local server use one of:

- **MCP Inspector:** `npx @modelcontextprotocol/inspector`, transport "Streamable HTTP", URL `http://localhost:8000/mcp`.
- **Claude Code:** `claude mcp add --transport http checkbook-local http://localhost:8000/mcp`
- **Claude Desktop:** the stdio bridge, `python stdio_bridge.py http://localhost:8000/mcp`, registered as a local MCP server. See [Testing](TESTING.md).

### 4. Verify

```bash
curl -X POST http://localhost:8000/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"ping"}'
```

You can also test with Claude by asking it to search your data, or use [Testing](TESTING.md) for more options (MCP Inspector, full test script).

---

## Production Deployment

### 1. Fork & Configure

1. Fork [this repository](https://github.com/codeforanchorage/anchorage-checkbook-mcp)
2. Clone your fork
3. Create config: `cp config-anchorage-checkbook.yaml config.yaml`
4. Keep **exactly one** plugin enabled, and keep the two config files byte-identical

### 2. Deploy to AWS

```bash
./scripts/deploy.sh --environment staging
```

The script validates the config, builds the package from `uv.lock`, shows the Terraform plan and applies it after you confirm. It refuses uncommitted changes, so commit first. It prints the **API Gateway URL**, the one public endpoint (rate limited, no API key).

The Terraform in this repo is wired to the Code for Anchorage AWS account. Before a first deploy to your own account, read [Deploying your own copy](DEPLOYMENT.md#deploying-your-own-copy): the state backend, the WAF setting and the names in the tfvars files have to be yours.

### 3. Connect via Claude Connectors (Production)

Connect using **Claude Connectors** (same steps on both Claude.ai and Claude Desktop):

1. Go to **Settings** → **Connectors** (or **Customize** → **Connectors** on claude.ai)
2. Click **Add custom connector**
3. Enter a name (e.g. "Anchorage Open Checkbook") and your API Gateway URL

Get the URL:

```bash
cd terraform/aws
terraform workspace select anchorage-checkbook-staging   # or -prod
terraform output -raw api_gateway_url
```

The output already includes `/mcp`.

### 4. Updating

To update config or code: edit `config-anchorage-checkbook.yaml` (and copy it to `config.yaml`) or your code, commit, then run `./scripts/deploy.sh --environment <staging|prod>` again.

---

## Troubleshooting

| Issue | Solution |
|-------|----------|
| `ModuleNotFoundError` (`core`, `server`, `aiohttp`) | `pip install -r requirements-dev.txt` |
| "Multiple Plugins Enabled" | Enable only one plugin in `config.yaml` |
| Claude can't connect | Verify URL includes `/mcp`, check connector is enabled in the chat |
| Lambda 500 error | Check CloudWatch logs, validate config |
| Plugin init fails | Check API URLs, keys, and network connectivity |

---

## Next Steps

- [Architecture](ARCHITECTURE.md) – System design, built-in plugins, custom plugins
- [Deployment](DEPLOYMENT.md) – AWS details, monitoring, cost
- [Testing](TESTING.md) – Local testing (Terminal, Claude, MCP Inspector)

---

## Support

[GitHub Issues](https://github.com/codeforanchorage/anchorage-checkbook-mcp/issues)
