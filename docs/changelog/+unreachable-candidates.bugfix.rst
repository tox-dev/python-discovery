Skip interpreters the current user can't reach instead of raising ``PermissionError`` on Python 3.13 and earlier. One
such entry in a uv store no longer hides the other installs.
