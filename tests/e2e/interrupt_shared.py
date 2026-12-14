"""Exit a disposable restore process at a precise write boundary, bypassing finally."""

import os
import sys

from helpers import ROOT

sys.path.insert(0, str(ROOT))


def interrupt(point, args):
    from immich_ctl.album import AlbumClient
    from immich_ctl.restore_shared import main

    request = AlbumClient.request
    promoted = False

    def write(client, method, path, body):
        nonlocal promoted
        create = method == "POST" and path == "/albums"
        if create and point == "before-create":
            os._exit(86)
        if body.get("role") == "editor" and point == "before-promotion":
            os._exit(86)
        result = request(client, method, path, body)
        if create and point == "created":
            os._exit(86)
        if body.get("role") == "editor":
            promoted = True
            if point == "promoted":
                os._exit(86)
        if promoted and path.endswith("/assets") and point == "contributed":
            os._exit(86)
        if promoted and body.get("role") == "viewer" and point == "demoted":
            os._exit(86)
        return result

    AlbumClient.request = write
    return main(args)


if __name__ == "__main__":
    sys.exit(interrupt(sys.argv[1], sys.argv[2:]))
