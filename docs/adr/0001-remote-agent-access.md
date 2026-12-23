# Host agent access in Basar and keep generation under Basar's control

Basar will host a remote MCP endpoint alongside FastAPI, with browser-based OAuth authorization through the user's existing Clerk identity, rather than requiring a local installation or manually distributed tokens. Agents can read brand kits and develop briefs, but Basar applies the current kit, resolves the brand's active provider key privately, and runs the same generation workflow as the web app. This keeps creative decisions flexible without duplicating brand rules or giving agents unrestricted access to a paid provider.

## Consequences

- V1 supports listing, inspecting, creating and updating brands, reading and updating kits, uploading logos, checking provider readiness, generating images, browsing history and retrieving results. Credential management, deletion and administration stay outside MCP.
- Separate read, modification and paid generation permissions. Basar enforces user-configurable limits on autonomous generation; client confirmation prompts alone cannot enforce a budget. Provider usage remains on the user's account, with no separate MCP billing in V1.
