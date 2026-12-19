Fix disk caching on POSIX with a umask such as ``0002``. Previously, ``DiskCache`` created group-writable directories
and rejected them on each lookup.
