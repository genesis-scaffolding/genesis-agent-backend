# ADR-058: Naming the ACME credential env var

## Title

Naming the ACME credential env var

## Context

The cluster's ingress proxy issues its wildcard certificate with the DNS-01
challenge, so Lego needs a DNS provider credential. The credential's
environment variable name was hard-wired in the traefik spec
(`GODADDYV3_PERSONAL_ACCESS_TOKEN`) while the provider itself was an
option. A Cloudflare, DigitalOcean, Gandi, Linode or Vultr token therefore
reached Lego under a name its client never reads: the proxy came up, the
resolver found no credential, and no certificate was ever issued. Nothing
failed loudly — the credential was simply in the wrong place.

Lego reads a different variable per provider, and the names are not
guessable from the provider name (`cloudflare` reads
`CLOUDFLARE_DNS_API_TOKEN`, `digitalocean` reads `DO_AUTH_TOKEN`, `gandi`
reads `GANDI_API_KEY`). The framework could carry a provider-to-variable
table, but that table would be Lego knowledge inside a generic service
framework, and it would freeze the list at the framework's release.

The operator knows which provider they run, and what that provider's client
reads. The decision is therefore to let the operator name the variable.

Forces:

- The operator names the variable. The framework does not own a provider
  table.
- The generalised template of the service must not change shape to serve
  one service. A new option type, a new placeholder and a new spec block
  are all out.
- The default must not change: an untouched installation keeps working
  exactly as it does now.
- A name that cannot be a variable must be refused before the stack starts,
  not discovered by the absence of a certificate.

## Decision

### 1. The variable name is an ordinary string option

The traefik spec declares `dns_credential_env` in its `options:` block
(group `TLS`): a `string` option whose default is
`GODADDYV3_PERSONAL_ACCESS_TOKEN` — byte-identical to the name that is
hard-wired today, so an untouched installation is unchanged. The option's
`ui_help` lists the names Lego reads for the providers a single credential
can serve.

No new option type is introduced: `string` and `ui_help` already exist in
the option DSL (ADR-036).

### 2. The compose template renders the credential under that name

The template's `environment:` block writes the credential under a quoted key
that carries the option:

```yaml
"$options.dns_credential_env": "$options.dns_api_token"
```

The compose template is one string, substituted as text, so a placeholder in
a quoted key is substituted in place — the loader needs no change. The
quoted form also keeps the rendered file parseable when the option is
empty: the key becomes `""`, a real YAML key that the guard below reads.

### 3. The compose render refuses a file with an invalid variable name

`ComposeService._render_compose_file` parses the rendered body (best effort)
and refuses to write a file whose `environment:` block declares a variable
whose name is empty or does not match `[A-Z_][A-Z0-9_]*`. The refusal is a
`ValueError`, like the `$auto_port` marker guard next to it: the file is not
written, the container does not start, and the worker stays up.

The rule is generic — it knows nothing about Traefik or Lego — and so is
the message ("the option that names it is empty"). The actionable hint
lives in the option's `ui_help` and on the orchestrator's Ingress page, not
in the framework.

Upper-case only: every credential variable Lego reads is upper-case, and a
lower-case name is a silent failure — the client never looks for it.

### 4. The Ingress page names the variable

The orchestrator's Ingress page carries the same field
(`ingress.dns_credential_env`) and pushes it in the config body's `options`
section (ADR-046). The toolkit's half is recorded in ADR-025 of
`genesis-infrastructure-toolkit`.

### 5. Rejected: a provider table in the framework

The first round of this task proposed a `credential_env:` spec block, a
`$credential_env` placeholder and a provider-to-variable table in the
framework. It was rejected: "I don't want to have such complicated change
to the generalised template of service to just serve this particular
service. Instead, introduce the option for user to explicitly name the ENV
var to store the ACME credential env var." (Gen, 29 Nov 2026). The
framework keeps no knowledge of DNS providers.

## Status

Proposed. Task `t-2z2wtc`. Plan:
[`docs/arch/plans/plan-058-naming-the-acme-credential-env-var.md`](../plans/plan-058-naming-the-acme-credential-env-var.md).

## Consequences

- Positive: any DNS provider Lego supports can be used, by naming the
  variable its client reads. The worker half does not need a toolkit
  release to be usable.
- Positive: no provider table to keep in step with Lego's releases, and no
  new placeholder or option type in the framework.
- Positive: a name that cannot be a variable is refused at start, with a
  message, instead of producing a proxy that never gets a certificate.
- Negative: the operator can name a variable Lego does not read — the
  framework cannot know the provider's variable name without the table this
  ADR rejects. The hint on the option and on the Ingress page are the
  defence.
- Negative: a well-formed but wrong name stays invisible to the framework.
  The proxy comes up, and no certificate is issued.
- Neutral: the GoDaddy default is unchanged; the option's value is stored
  verbatim in the service's own override file (ADR-057).
- Neutral: the render guard applies to every compose service. The check is
  narrow (variable names only), every shipped spec's names are valid
  upper-case names, and a body that does not parse is left alone.

## Cross-references

- ADR-036 in this repo: the options DSL and the configure panel.
- ADR-046 in this repo: the orchestrator-supplied service options.
- ADR-057 in this repo: the per-service option overrides.
- ADR-025 in `genesis-infrastructure-toolkit`: the Ingress page's field and
  the pushed option.
