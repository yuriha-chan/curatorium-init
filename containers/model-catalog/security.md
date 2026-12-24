# Model catalog service security model

This service is a read-only reporter of the model routes that the LLM service currently exposes. It answers one question ("which provider/model pairs can be selected right now"), so that dialogue callers such as agents can enumerate spawnable model IDs instead of guessing them.

It keeps no persistent state: it has no database, no /data files and no cache. It has no network access, no host mounts and no shared storage, and it holds no framework privileges. Its only outbound call is the LLM service's `available_models` operation under the LLM `catalog` scope, which requires its approved access grant; that scope authorizes only the read-only model listing and no inference, route selection, provider configuration or credential operation. A denied or failing call is reported as the credential-free error `llm_unavailable`.

What it returns is non-secret metadata only: provider identifiers, model identifiers, display names from the provider catalog, the currently selected default route and provider error codes. Provider credentials, OAuth data, prompts, user content and agent history are neither requested nor returned, and error details are reduced to allowlisted short codes and HTTP status values before being returned.

Callers are authorized by the framework connection ACL, which is the only grant that admits a request. The service additionally rejects any request whose framework-attested source type is not `agent` or `dialogue`, or whose attested scope does not contain `basic`; the caller identity and scopes are never read from request fields. Requests are restricted to the single operation `models` with an optional, length-bounded `provider` filter string, and any other field is rejected with `invalid_request`.

Provider catalog entries and names are treated as untrusted data: they are type-checked, length-bounded, de-duplicated and clipped before being returned as data. They never influence authorization, limits or control flow. The service cannot approve, apply or propose configuration changes, cannot read agent history and cannot execute commands.
