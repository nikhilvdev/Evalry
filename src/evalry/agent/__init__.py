"""Tier 4 agent tasks (plan §4): a model works in a sandboxed repository with a fixed tool set, under hard limits.

``loop`` runs the agent, ``tools`` defines what it may do, and ``claude`` and ``remote`` are the model clients (direct, and
through the generator service so the provider key never enters a worker or a runner).
"""
