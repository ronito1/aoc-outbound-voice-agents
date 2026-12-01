"""Closed-loop simulator for the outcome-first agent loop.

Treat this package as the outside world: the controller may only talk to it
over HTTP (`server.py`) and read the event files it writes. It never imports it.
"""
