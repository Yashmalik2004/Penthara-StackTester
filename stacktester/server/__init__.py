"""StackTester control-plane API for the web dashboard.

This package exposes the existing Planner, Executor and Analyzer through HTTP.
It does not contain fault-injection, metrics or scoring logic of its own; every route
delegates to the ``stacktester`` modules that the CLI scripts already use.

Run from the repository root:

    uvicorn stacktester.server.main:app --port 8090
"""
