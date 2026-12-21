"""Crash a disposable single-account restore without running Python cleanup."""

import os
import sys

from helpers import ROOT

sys.path.insert(0, str(ROOT))


def interrupt(point, existing, args):
    from immich_ctl import restore_apply as apply
    from immich_ctl.asset_upload import AssetUploadClient
    from immich_ctl.restore import main

    original_record = apply.record
    original_upload = AssetUploadClient.upload
    original_request = AssetUploadClient.request
    original_digest = apply.completion_digest
    recorded = 0

    def stop(boundary):
        if point == boundary:
            os._exit(86)

    def record(db, kind, source, destination):
        nonlocal recorded
        original_record(db, kind, source, destination)
        if kind == "asset":
            recorded += 1
            if recorded == 3:
                stop("checkpoint")

    def upload(client, original, motion):
        if original.checksum in existing:
            raise AssertionError("Resume attempted to re-upload an existing original")
        if motion is not None:
            stop("before-still")
        result = original_upload(client, original, motion)
        stop("uploaded")
        return result

    def request(client, method, path, body):
        create = method == "POST" and path == "/albums"
        if create:
            stop("before-create")
        result = original_request(client, method, path, body)
        if method == "POST" and path == "/stacks":
            stop("stack")
        if create and body["assetIds"]:
            stop("created")
        if method == "PATCH" and "albumThumbnailAssetId" in body:
            stop("cover")
        return result

    def digest(*args, **kwargs):
        stop("before-complete")
        return original_digest(*args, **kwargs)

    apply.record = record
    AssetUploadClient.upload = upload
    AssetUploadClient.request = request
    apply.completion_digest = digest
    return main(args)


if __name__ == "__main__":
    sys.exit(interrupt(sys.argv[1], set(sys.argv[2].split(",")), sys.argv[3:]))
