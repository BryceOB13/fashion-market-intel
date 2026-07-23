"""Service layer package.

Implements the Architecture sheet "Service layer" row: FastAPI provides a
typed API surface for queries, evidence, signals and agent tools, and
exposes task-specific endpoints rather than raw database access. Importing
this package never requires fastapi; the framework is imported lazily
inside fmi.api.main.create_app.
"""
