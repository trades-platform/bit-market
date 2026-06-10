"""Scheduler service package.

A dedicated, single-process scheduler (``python -m app.scheduler``) drives the
jobs defined here. This package holds the code-side pieces shared by that process
and the web app: the job registry, the job-execution context, trigger building,
the run/dispatch logic, and the built-in job functions.
"""
