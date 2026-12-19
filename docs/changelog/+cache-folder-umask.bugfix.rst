Create ``DiskCache`` folders writable only by their owner. Under a group-writable umask such as ``0002``, discovery
rejected the folders it had just created, so it never cached anything and warned on every lookup.
