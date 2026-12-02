"""Disclosure router: per-turn control over what a persona may reveal.

A small model labels the student's latest turn (schema.RouterDecision); plain
code (policy.py) turns that label into a short instruction for the persona.
Nothing outside this package imports it yet, so it changes no existing
behavior until it is wired in behind a flag.
"""
