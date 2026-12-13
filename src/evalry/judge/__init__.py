"""LLM judging and its governance (plan §6): a judge may score, but only a calibrated judge may gate.

``base`` is the judge interface, ``claude`` the Anthropic judge, ``remote`` the client of the judge service, ``service`` the
service that holds the provider key, and ``calibration`` the evidence (agreement with human labels, stability, injection
resistance) that decides whether a judge version may gate.
"""
