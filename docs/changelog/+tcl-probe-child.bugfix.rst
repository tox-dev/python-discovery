With ``TCL_LIBRARY`` set, importing ``python_discovery`` no longer loads Tcl into the importing process. Tcl's fork
handler started a notifier thread in every later fork child of that process, which could hang ``subprocess`` on macOS
before ``exec``; the Tcl and Tk library lookup for the running interpreter now runs in a child process.
