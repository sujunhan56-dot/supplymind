"""Stage-2 multi-objective optimisation (optional OR-Tools dependency).

The optimiser only computes candidate actions. It never approves,
executes, mutates inventory or rolls back; DRAFT persistence stays with
PlanGenerator.persist and human approval stays in app.workflow.
"""
