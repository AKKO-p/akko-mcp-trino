# Examples

| File | What it shows |
|---|---|
| [`mcp.json`](mcp.json) | the host configuration for Cursor and the hosts that read the same `mcpServers` format, over HTTP |
| [`cursor.json`](cursor.json), [`claude-desktop.json`](claude-desktop.json) | Cursor and Claude Desktop over HTTP with the user's token; Claude Desktop through the `mcp-remote` bridge |
| [`cursor-oauth2.json`](cursor-oauth2.json), [`claude-desktop-oauth2.json`](claude-desktop-oauth2.json) | the same hosts launching the server over stdio, signed in by Trino's own browser login (`oauth2`) |
| [`vscode-mcp.json`](vscode-mcp.json), [`vscode-mcp-stdio.json`](vscode-mcp-stdio.json) | VS Code's `.vscode/mcp.json`, over HTTP and over stdio; the token and the client secret are asked through `inputs` and kept out of the file |
| [`check_host_config.py`](check_host_config.py) | checks one of these files without the host: starts or reaches the server as the host would, lists the tools, calls `search_columns`, and `describe_table` with `--describe` |
| [`mcp-stdio.json`](mcp-stdio.json) | Claude Desktop or Cursor launching the server over stdio (`uvx akko-mcp-trino==0.10.1`), the user's token in `MCP_USER_TOKEN` |
| [`agent.py`](agent.py) | a complete agent on any OpenAI-compatible model (Mistral, through La Plateforme, OpenRouter or LiteLLM; or any other provider), driving the MCP tools with the user's token: `search_columns` to find where the data lives, `describe_schema` to learn it, `execute_query` to read it |
| [`mistral_agents.py`](mistral_agents.py) | an agent on Mistral's Agents API with the official `mistralai` SDK, whose MCP client runs in your process with the user's token |

[Connect an MCP host](../docs/en/hosts.md) walks through each of them.

The server verifies the user's token at the door (its audience must be the
server's own) and, by default, runs every query as that user, with a token for
Trino it obtains by token exchange: what the agent reads is what Trino lets that
user read, and nothing the agent sends through the server can write.
