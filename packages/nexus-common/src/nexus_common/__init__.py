"""Shared infrastructure for Cyron Nexus (architecture.md section 4).

Planner-owned modules (implemented): config, errors, context, http (app factory), observability.metrics,
db.migrate, models, celery_app, testing.fixtures.
Worker-owned modules (stubs raising NotImplementedError until their task lands): see packages/nexus-common/README.md.
"""
