package nexus.authz

# Minimal, fail-closed seed bundle for the compose OPA container.  The full P1-P5 policy is delivered by the
# gateway/authorisation task; this file only makes `/bundle` loadable and keeps default-deny behaviour.
default allow := false
