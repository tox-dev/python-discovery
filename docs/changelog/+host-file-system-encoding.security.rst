Interpreter discovery under a non-UTF-8 locale could run and return a different file than the one requested. Reported
paths are now decoded with the file system encoding of the querying process, and cache entries are reused only under
the encoding they were written with.
