With ``TCL_LIBRARY`` set, :class:`~python_discovery.PythonInfo` for the running interpreter no longer loads Tcl into
that process outside Windows, which happened on the first :meth:`~python_discovery.PythonInfo.from_exe`,
:meth:`~python_discovery.PythonInfo.current` or ``PythonInfo()`` call. Tcl's fork handler started a notifier thread in
every later fork child of the process, which could hang ``subprocess`` on macOS before ``exec``. The Tcl and Tk
libraries now come from the interrogation script run in a child process. Windows has no fork and still asks Tcl in
process.
