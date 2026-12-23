# Basar MCP: first release

The [architecture decision](adr/0001-remote-agent-access.md) records the agreed scope. The interface below is a proposal, not a deployed API.

## Example: three Ramadan posts

1. The user connects an agent to Basar and authorizes reading and generation, without allowing edits to the brand.
2. The agent lists accessible brands and resolves Coffee House to a brand ID. If two names match, it asks which one before spending anything.
3. It reads the kit and checks provider readiness. If a key is missing, it links to the brand's Keys page rather than asking for a secret in chat.
4. The agent develops three briefs and submits one request per image. Basar applies the current kit to each without changing it.
5. The agent returns previews where supported and links to the saved results. If only two requests fit the limit, it reports two results and one skipped request.

## Proposed tools

| Permission | Tools | Boundary |
| --- | --- | --- |
| Read | list_brands, get_brand, get_brand_kit, get_generation_options | Return available presets and provider readiness, never credentials or vault references. |
| Read | list_generations, get_generation | Paginate history; return result metadata and a usable image link for successful attempts. |
| Modify | create_brand, update_brand, update_brand_kit, upload_logo | Validate changes like the web app. Reject stale edits rather than silently overwriting newer work. |
| Generate | generate_image, get_generation_status | Submit one brief against an explicit brand and provider. Checking status never triggers a provider call. |

## Implementation checks

- Validate MCP access tokens for the intended resource separately from browser session JWTs. Resolve the user from verified identity, then check the connection, permission and brand ownership on every operation. Test revocation and cross-user IDs.
- Share application logic with the [generation router](../backend/app/routers/generations.py). It currently creates a pending row and waits for the provider; ordinary history hides unfinished work. Keep history unchanged and expose an authorized status lookup for submitted requests.
- Start with a user-set daily count of provider submissions across agent connections, not a dollar estimate. Atomically reserve allowance and associate a request ID with the user, connection and normalized input before dispatch. Replays return the existing attempt; changed input with the same ID fails. Never automatically resubmit an uncertain provider outcome.
- Verify OAuth discovery, consent, reconnect, logo transfer and image rendering in Claude and Codex before release. Test a lost response after provider submission and concurrent requests for the last allowance. Confirm that a retried request consumes neither a second slot nor a second provider call.
