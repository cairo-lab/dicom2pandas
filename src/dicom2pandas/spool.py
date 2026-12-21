# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Hold batches of results on disk until every file has been seen.

Records are kept exactly as read: types can only be chosen once all batches are
in, and converting a batch any earlier would lose information.
"""

import gc
import pickle
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def _without_gc():
    """Pause cycle collection, which dominates the cost of loading many objects.

    Records hold no reference cycles, so nothing is left uncollected.
    """
    enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()


class Spool:
    """An append-only sequence of batches, stored as one file each.

    The directory must be private to this run: loading a pickle can run code.
    """

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.paths = []

    def append(self, batch: list) -> None:
        path = self.directory / f"{len(self.paths):06d}.pickle"
        with path.open("wb") as handle, _without_gc():
            pickle.dump(batch, handle, protocol=pickle.HIGHEST_PROTOCOL)
        self.paths.append(path)

    def __iter__(self):
        """Yield each batch once, deleting its file to free the space."""
        for path in self.paths:
            with path.open("rb") as handle, _without_gc():
                batch = pickle.load(handle)
            path.unlink()
            yield batch
