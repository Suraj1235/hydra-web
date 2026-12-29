"""Local decisions (§13.5): goal inputs, intent, shortlist, grounding, loops, page state.

Why its own package: most of a task's choices are made here without a model
call, and every one is measurable.
"""
