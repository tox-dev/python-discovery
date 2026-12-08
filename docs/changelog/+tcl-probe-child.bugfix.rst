With ``TCL_LIBRARY`` set, :class:`~python_discovery.PythonInfo` no longer loads Tcl into the calling process outside
Windows, so its later ``subprocess`` calls can no longer hang on macOS before ``exec``.
