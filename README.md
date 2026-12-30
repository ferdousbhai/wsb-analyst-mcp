[![MseeP.ai Security Assessment Badge](https://mseep.net/pr/ferdousbhai-wsb-analyst-mcp-badge.png)](https://mseep.ai/app/ferdousbhai-wsb-analyst-mcp)

# WSB Analyst MCP Server

[![Trust Score](https://archestra.ai/mcp-catalog/api/badge/quality/ferdousbhai/wsb-analyst-mcp)](https://archestra.ai/mcp-catalog/ferdousbhai__wsb-analyst-mcp)

A Model Context Protocol (MCP) server for reading WallStreetBets posts, comments, shared links, and trending tickers from Claude or other MCP clients.

<a href="https://glama.ai/mcp/servers/ferdousbhai/wsb-analyst-mcp">
  <img width="380" height="200" src="https://glama.ai/mcp/servers/ferdousbhai/wsb-analyst-mcp/badge" alt="WSB Analyst Server MCP server" />
</a>

## Trading options?

**[spicy.trade](https://spicy.trade)** reads the WallStreetBets hot page every morning before the open, checks the names against live options data, and publishes a daily options brief. It also has catalysts and SEC filings, and, through your own tastytrade login, live quotes, IV rank, Greeks and guarded orders in Claude and Gemini (web and mobile).

- **1-click tastytrade on Claude / Gemini:** connect `https://spicy.trade/mcp/tastytrade`.
- **Public research and daily brief, no account needed:**

```bash
claude mcp add --transport http spicytrade https://spicy.trade/mcp
codex mcp add spicytrade --url https://spicy.trade/mcp
agy mcp add spicytrade https://spicy.trade/mcp
```

Free covers research with no account and, on your own tastytrade login, live quotes, chains, Greeks and guarded defined-risk orders for 1 brokerage account. [SpicyTrade Pro](https://spicy.trade/pricing) (`$10/mo` or `$99/yr`, 14-day free trial) emails you when something happens to a position you hold (a new SEC filing, a catalyst, a date you set, expiry), beside your own reason for holding it. It also adds multi-account and multi-broker access. Local CLI setup: [spicy.trade/connect](https://spicy.trade/connect). Nothing it returns is investment advice.

## Features

- Filter hot WallStreetBets posts by score, comment count, and flair
- Fetch post details, comments, and external links (cached for 5 minutes)
- Pull trending tickers from ApeWisdom filtered against US exchange symbol lists
- Include prompt templates for market analysis and ticker movers
- Report MCP progress updates during multi-step fetches

## Requirements

- [uv](https://docs.astral.sh/uv/)
- Reddit API credentials
- [Claude Desktop](https://claude.ai/download) or another MCP client

## Setting Up Reddit API Credentials

Create a Reddit script app to get `REDDIT_CLIENT_ID` and `REDDIT_CLIENT_SECRET`:

1. Sign in to Reddit and open [reddit.com/prefs/apps](https://www.reddit.com/prefs/apps).
2. Click **create another app...** (or **create an app...**).
3. Fill in the required fields:
   - `name`: any name (e.g., `WSB Analyst MCP`)
   - `app type`: **script**
   - `redirect uri`: `http://localhost:8000` (required by Reddit's form; any valid URL works)
4. Click **create app**.
5. Copy the credentials from the new app entry:
   - `REDDIT_CLIENT_ID`: the string directly under **personal use script**
   - `REDDIT_CLIENT_SECRET`: the string labeled **secret**

## Configuration for Claude Desktop

Open Claude Desktop's configuration file:

- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`

Add the following configuration:

```json
{
  "mcpServers": {
    "wsb-analyst": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/ferdousbhai/wsb-analyst-mcp",
        "wsb-analyst"
      ],
      "env": {
        "REDDIT_CLIENT_ID": "your_client_id_here",
        "REDDIT_CLIENT_SECRET": "your_client_secret_here"
      }
    }
  }
}
```

Restart Claude Desktop.

## Using with Claude Desktop

Once configured, the server's tools and prompts appear in the client's tools/connectors menu.

Example queries:

- "What are the top trending stocks on WallStreetBets today?"
- "Analyze recent WallStreetBets posts and tell me about potential market opportunities"
- "What external resources are WSB users sharing about AMD stock?"

## Available Tools

### `find_top_posts`

Scans hot `r/wallstreetbets` posts (paginating the full hot listing unless `scan_limit` is set), filters them by score, comment count, and flair, and returns the highest-scoring matches along with scan metadata (`scanned_posts`, `matched_posts`, `scan_truncated`). Cached for 5 minutes.

Parameters:

- `min_score` (default: 100): Minimum upvotes required
- `min_comments` (default: 10): Minimum comments required
- `limit` (default: 10): Maximum posts to return
- `excluded_flairs` (default: `["Meme", "Shitpost", "Gain", "Loss"]`): Post flairs to exclude
- `scan_limit` (default: `null`): Optional maximum number of hot posts to scan (must be at least `limit` when set)

### `fetch_post_details`

Fetches metadata, loaded comments (sorted by score), comment truncation metadata (`loaded_comments`, `total_comments`, `comments_truncated`), and external links extracted from the post and all loaded comments. Cached for 5 minutes.

Parameters:

- `post_id`: Reddit post ID
- `comment_limit` (default: `null`): Optional maximum number of top-scored comments to return (all loaded comments when omitted)

### `fetch_batch_post_details`

Fetches details for a list of Reddit post IDs (`post_ids`), with an optional `comment_limit` per post.

### `fetch_detailed_wsb_posts`

Filters hot WSB posts and fetches full details, comments, and external links for each match. Accepts the same parameters as `find_top_posts` plus optional `comment_limit`.

### `get_external_links`

Collects sorted, unique external links from top WSB posts and all of their loaded comments. Accepts `min_score`, `min_comments`, `limit`, `excluded_flairs`, and `scan_limit` (same defaults as `find_top_posts`).

### `get_top_trending_tickers`

Fetches all ApeWisdom pages for a filter, keeps tickers listed on NASDAQ or other US exchanges, and returns the top tickers by upvotes and by mentions.

Parameters:

- `num_stocks` (default: 20): Number of top tickers to take by upvotes and by mentions
- `filter` (default: `wallstreetbets`): ApeWisdom filter category (e.g., `wallstreetbets`, `all`)

## Prompt Templates

### `/analyze_wsb_market`

Builds a structured WSB market report using `fetch_detailed_wsb_posts` and `get_external_links`.

### `/find_market_movers`

Analyzes catalysts and sentiment for an optional `ticker` or across the most active WSB stocks, using `find_top_posts` with `fetch_post_details` or `fetch_batch_post_details`.

## Integrating with Firecrawl MCP Server

Pair this server with the [Firecrawl MCP Server](https://github.com/firecrawl/firecrawl-mcp-server) so your MCP client can scrape and read the pages returned by `get_external_links` and `fetch_post_details`.

## License

MIT
