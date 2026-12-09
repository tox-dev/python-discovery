Discovery no longer runs a program that a ``pyvenv.cfg`` beside the requested interpreter names as its base interpreter
when that program lies outside the interpreter's base install. It searches the base install instead, so a copied
interpreter next to such a file now fails with ``failed to detect`` and runs nothing.
