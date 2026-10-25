"""Typed clients for internal services (contracts/internal.yaml). Worker-owned (task gateway-core).
Each method forwards the caller's Principal via X-Nexus-Principal and maps upstream problems 1:1."""

from __future__ import annotations
