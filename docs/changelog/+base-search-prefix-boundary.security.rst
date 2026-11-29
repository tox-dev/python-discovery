Resolving an environment to its base interpreter no longer searches a sibling of the base prefix for an interpreter,
where another user could plant one. This happened when the environment's resolved directory only shares a string prefix
with the environment, such as ``venv`` linked to ``venv-3.11``.
