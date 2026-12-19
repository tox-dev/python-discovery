``SimpleVersion.__le__`` and ``SimpleVersion.__ge__`` now return ``NotImplemented`` for non-``SimpleVersion`` operands, matching ``__lt__`` and ``__gt__`` and allowing reflected comparisons.
