:meth:`~python_discovery.PythonInfo.from_exe` now keys its caches on the absolute executable path and copies cached
instances when ``executable`` differs, so relative paths follow working-directory changes and alternate path spellings
do not mutate previously returned :class:`~python_discovery.PythonInfo` objects.
