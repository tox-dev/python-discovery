A relative path spec such as ``../venv/bin/python`` is no longer joined to ``PATH`` entries or searched for among
uv-managed installs, so its ``..`` segments can no longer run a file outside ``PATH``.
