# SPDX-FileCopyrightText: Amutable GmbH <https://amutable.com/>
# SPDX-License-Identifier: MPL-2.0

"""Read files from the cache shim's file server, and push files to it.

`tine buck` sets TINE_CACHE_FILES to the URL of the file server when a shared cache is configured. The
actions that download sources read it from their environment. The URL contains a secret token, so it never
goes on a command line or into a message.

The client uses http.client, which never connects through a proxy. urllib sends a request for a loopback
address to the proxy in `http_proxy` too, and the proxy would see the token.
"""

import http.client
import os
import sys
import urllib.parse
from types import TracebackType
from typing import Self

SHIM_FILES = "TINE_CACHE_FILES"

# A push with the query `REPLACE` makes the shim replace the bucket's copy of a file. The file server in
# remote_cache/fileserver.py reads the same query.
REPLACE = "replace"


def url(prefix: str) -> str | None:
    """The URL of `prefix` on the shim's file server, or None without a shared cache."""
    files = os.environ.get(SHIM_FILES)
    return f"{files}/{prefix}" if files else None


class Connection:
    """A connection to the file server for the files below the URL of one prefix.

    Every warning starts with `name`.
    """

    def __init__(self, url: str, name: str) -> None:
        split = urllib.parse.urlsplit(url)
        self.path = split.path
        self.name = name
        self.connection = http.client.HTTPConnection(split.netloc, timeout=600)
        # `reachable` turns False once a request fails to reach the shim.
        self.reachable = True

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, traceback: TracebackType | None
    ) -> None:
        self.connection.close()

    def warn(self, message: str) -> None:
        print(f"{self.name}: {message}", file=sys.stderr)

    def get(self, path: str) -> bytes | None:
        """The file at `path`, or None when the shim doesn't have it or can't be reached."""
        try:
            self.connection.request("GET", f"{self.path}/{urllib.parse.quote(path)}")
            with self.connection.getresponse() as response:
                data = response.read()
        except (OSError, http.client.HTTPException) as error:
            self.warn(f"reading from the cache shim failed: {error}")
            self.reachable = False
            return None
        if response.status == 200:
            return data
        if response.status != 404:
            self.warn(f"the cache shim answered {response.status} for {path}")
        return None

    def push(self, path: str, data: bytes, replace: bool) -> bool:
        """Hand a file to the shim, which publishes it to the bucket.

        A failure only warns. Returns False when a push of another file would fail the same way.
        `replace` makes the shim replace the bucket's copy of the file.
        """
        query = f"?{REPLACE}" if replace else ""
        try:
            self.connection.request("PUT", f"{self.path}/{urllib.parse.quote(path)}{query}", body=data)
            with self.connection.getresponse() as response:
                response.read()
        except (OSError, http.client.HTTPException) as error:
            self.warn(f"pushing to the cache shim failed: {error}")
            self.reachable = False
            return False
        if response.status == 403:
            # The shim of a reader publishes nothing.
            return False
        if response.status == 502:
            # The shim could not write to the bucket. It counted the failure, and every other file would
            # wait for the same timeout.
            self.warn(f"the cache shim could not publish {path}; see `tine cache-status`")
            return False
        if response.status != 204:
            self.warn(f"the cache shim answered {response.status} for {path}")
        return True
