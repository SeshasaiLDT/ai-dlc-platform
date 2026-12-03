"""Browser-facing application services (Epic AIDLC-10): access, routing, approvals, administration.

Each service is a thin, authorized application boundary over existing platform components. They
add no store of their own; identity comes from the authenticated principal and is never read from
a request.
"""
