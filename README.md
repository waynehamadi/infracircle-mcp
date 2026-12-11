# infracircle MCP server

Find the best bare metal server from your AI assistant. [infracircle](https://infracircle.dev) lists the dedicated servers of thousands
of providers with their monthly price, CPU, cores, RAM, storage, transfer, location, and each provider's rating and reliability. This
server lets Claude, Cursor, VS Code or any MCP client search them.

**URL:** `https://infracircle.dev/mcp` (Streamable HTTP). No key, no account. Docs: https://infracircle.dev/docs/mcp

## Add it

- **Claude Code:** `claude mcp add --transport http infracircle https://infracircle.dev/mcp`
- **Claude.ai and Claude Desktop:** Settings > Connectors > Add custom connector, URL `https://infracircle.dev/mcp`
- **Cursor** (`~/.cursor/mcp.json`): `{"mcpServers": {"infracircle": {"url": "https://infracircle.dev/mcp"}}}`
- **VS Code** (`.vscode/mcp.json`): `{"servers": {"infracircle": {"type": "http", "url": "https://infracircle.dev/mcp"}}}`

Then ask: *"I need a bare metal server in Europe with 16 cores and 128 GB of RAM under $200 a month. Which is the best?"*

## Tools

- **`find_servers`**: servers for a need: `min_cores`, `min_ram_gb`, `min_storage_gb`, `max_price_usd` (a month), `countries`,
  `regions`, `disk_types`, `ecc`, `arch`, `cpu`, and more. The best value comes first: what servers with the same CPU cores, RAM and
  storage usually cost, divided by this one's price. By default it keeps what infracircle.dev shows by default (providers rated 4 stars
  or more on 50 reviews or more, ECC memory, NVMe disks, stated transfer, a website in English) and each provider's best server once;
  `recommended: false` and `one_per_provider: false` turn those off. `sort: "price"` gives the cheapest first.
- **`get_provider`**: one provider's rating, reviews, the uptime its SLA promises, its outages in the last 90 days and its servers.

Each server comes with its price a month in US dollars and in its own currency, its specs and its order page at its provider.

## The API

The same searches without MCP: `GET https://infracircle.dev/api/v1/servers?min_cores=16&min_ram_gb=128&regions=Europe&max_price_usd=200`
and `GET https://infracircle.dev/api/v1/providers/<name>`. OpenAPI spec: https://infracircle.dev/api/v1/openapi.json. Docs: https://infracircle.dev/docs/api

## The code

`server.py` is the server that answers at that URL: Python's standard library only. To run your own on a copy of the data:

    curl -o servers.json https://infracircle.dev/servers.json
    python3 server.py --rows servers.json --port 9393
