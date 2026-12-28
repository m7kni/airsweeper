"""Authenticate a recording's selected results independently of how they are read."""

import hashlib
import json
import re
from contextlib import ExitStack, contextmanager

from . import bundles


def fingerprint(layers):
    if len(layers) == 1:
        return layers[0]["digest"]
    return hashlib.sha256(json.dumps(layers, sort_keys=True).encode()).hexdigest()


@contextmanager
def sources(root, ordinal, layers, legacy=None, *, spool=None, floor=0, snapshots=None):
    """Authenticate every selected source before publishing the recording."""
    if type(ordinal) is not int or ordinal < 1 or not layers:
        raise ValueError("invalid recording index")
    result = []
    readers = set()
    with ExitStack() as stack:
        for layer in layers:
            plan, attempt, rid, digest, names = (
                layer[k] for k in ("plan", "artifact", "legacy", "digest", "readers")
            )
            if not re.fullmatch("[a-f0-9]{64}", plan) or not names or readers.intersection(names):
                raise ValueError("ambiguous reader source")
            readers.update(names)
            if rid is not None:
                if snapshots is None:
                    snapshots = {}
                if legacy and legacy not in snapshots:
                    snapshots[legacy] = bundles.sha(legacy)
                if (
                    result
                    or attempt is not None
                    or type(rid) is not int
                    or rid <= 0
                    or not legacy
                    or snapshots[legacy] != digest
                ):
                    raise ValueError("wrong legacy snapshot")
                path = legacy.absolute()
                folder = path.parent
            else:
                if type(attempt) is not int or attempt <= 0:
                    raise ValueError("missing winning attempt")
                folder = root / plan / str(ordinal) / str(attempt)
                if folder.resolve(strict=True) != folder:
                    raise ValueError("unexpected result link")
                if spool is None:
                    bundles.verify(folder, digest)
                    path = folder / "harvest.db"
                else:
                    path = stack.enter_context(bundles.private_copy(folder, digest, spool, floor))
                with bundles.immutable(path) as db:
                    [(rid,)] = db.execute("SELECT id FROM recordings")
            result.append((path, rid, names, folder))
        yield result
