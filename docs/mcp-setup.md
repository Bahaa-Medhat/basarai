# Connect Basar to Claude Code or Codex

Use the deployed Basar **backend** URL with `/mcp` appended, such as
`https://api.example.com/mcp`. Ask the deployment owner for the real URL;
the Basar web app URL is where you sign in, not the MCP endpoint.

For a hosted environment, configure the backend's `MCP_ISSUER` as its public
HTTPS origin, `MCP_WEB_URL` as the Basar web app origin, and `MCP_SIGNING_KEY`
as a private deployment secret. Apply the repository's Supabase migrations and
configure Clerk for the deployed app before testing. Do not share the signing key,
Clerk credentials, OAuth tokens, or Provider Keys in chat or in the smoke record.

## Connect and grant permissions

**Claude Code:** In the project where you want to use Basar, run:

```sh
claude mcp add --transport http basar https://api.example.com/mcp
```

Open Claude Code, run `/mcp`, select **basar**, and authenticate in the browser.
See the [Claude Code MCP docs](https://code.claude.com/docs/en/mcp).

**Codex CLI:** Run:

```sh
codex mcp add basar --url https://api.example.com/mcp
codex mcp login basar
```

If adding the server already opens OAuth, complete that login instead of
starting it again. Open a new Codex session after connecting. See the
[Codex MCP docs](https://developers.openai.com/codex/mcp).

In the browser, sign in to Basar through Clerk. Check the client name and
requested permissions before approving, or decline if they are unexpected.
You can grant only permissions requested by the client:

- **Read:** List your Brands and read Brand Kits and Generation history.
- **Generate:** Submit paid Generations and check their status. Combine with
  Read to generate from an existing Brand without allowing edits.
- **Modify:** Create or update Brands and Brand Kits and upload logos. Leave
  this off unless the client needs to edit.

Before generating, add and activate a Provider Key for the test Brand in
Basar's **Keys** page. In **Account → Daily agent allowance**, save the number
of provider submissions allowed per UTC day. All your Agent Connections
share this limit; it is not a spending cap. Zero pauses agent submissions.
Use `get_generation_options` to check provider readiness, available presets,
and remaining allowance before submitting.

## Recover or reconnect

Record a distinct client request ID for each brief before calling
`generate_image`. If the response is interrupted, call
`get_generation_status` with the original ID on the same Agent Connection.
If replaying `generate_image`, use that same ID and the same inputs. Do not
automatically create a new ID for a pending or uncertain result; it could
submit and charge again. Open the successful result's image link or find it in
Basar history.

In **Account**, revoke the specific Agent Connection you want to disconnect.
If access is revoked or expires, authenticate again in Claude Code via
`/mcp`, or in Codex with `codex mcp logout basar` then `codex mcp login basar`.
Reconnection creates a new Agent Connection; it does not transfer request-ID
status access from the old connection. Check Basar history for completed work
rather than resubmitting blindly.

## Hosted smoke test

Use a dedicated test Brand, a non-sensitive PNG logo, and an account with an
active test Provider Key and an allowance sufficient for one submission per
client. Test the clients separately and record the date, deployed revision,
exact client versions (`claude --version`, `codex --version`), and observed
outcomes. Record failures or unsupported capabilities rather than passing a
step on the strength of an automated API test.

| Step and expected observation | Claude Code | Codex CLI |
| --- | --- | --- |
| Start OAuth and decline; no connection is created. Reconnect and consent; the named connection appears in Account. | Not run | Not run |
| With Read only, discover read tools; edit and generate tools are unavailable. | Not run | Not run |
| Reconnect with Read, Modify and Generate. Create or edit a test Brand and update its Brand Kit using current revisions; verify the changes in Basar. | Not run | Not run |
| Transfer a small PNG to `upload_logo` as base64 image content with the current Brand revision, not as a filesystem path. Verify the logo in Basar. | Not run | Not run |
| Submit one brief with a recorded request ID. Interrupt the response after dispatch if possible, then recover its status on the same connection without using a new request ID. | Not run | Not run |
| Display or open the returned image and verify it appears in Basar history. | Not run | Not run |
| Revoke this connection in Account; its next call is denied. Reauthenticate and verify read access works again. | Not run | Not run |

No hosted smoke run has been recorded. The backend acceptance tests run the
three-brief campaign over MCP with mocked provider responses; they do not
replace client verification.
