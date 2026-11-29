A relative path spec such as ``../venv/bin/python`` is now looked up only in the working directory. Discovery no
longer joins it to ``PATH`` entries or searches uv-managed installs for it, so ``..`` segments can no longer run a file
outside ``PATH``.
