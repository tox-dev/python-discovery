Include implementation, architecture, machine, free-threaded, and debug-build traits in
:meth:`~python_discovery.PythonInfo.discover_exe` cache keys so distinct interpreters sharing a prefix and version do
not return cached mismatches.
