"""Deployable composition of the platform on AWS (AIDLC-88).

Everything under this package is wiring: it builds the existing application services over
injected AWS clients and a trusted seed document. No policy lives here. The same functions are
exercised offline with the repository's local doubles (see ``tests/test_deployment_composition``).
"""
