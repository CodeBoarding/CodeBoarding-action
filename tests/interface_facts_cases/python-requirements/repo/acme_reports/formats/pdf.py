import numpy as np


def write(doc):
    try:
        from acme_utils.pdf import fast_write
    except ImportError:
        fast_write = None
    return fast_write
