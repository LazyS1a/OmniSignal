"""Low-copy JPEG derivatives; original encoded bytes are never changed.

The caller owns admission/format/pixel checks. This function consumes and closes
the opened image, including on failure. Do not pass a shared live Pillow image.
"""
import io
import os
from PIL import ImageOps

ENV = 'OMNISIGNAL_LOWCOPY_THUMBNAIL'


def enabled():
    return os.getenv(ENV, 'false').lower() in ('true', '1')


def thumbnail_jpeg(image, size, *, quality):
    working = image
    oriented = None
    try:
        if not enabled():
            # Original pixel operations and ordering, with explicit ownership.
            oriented = ImageOps.exif_transpose(image)
            working = oriented.convert('RGB')
        else:
            ImageOps.exif_transpose(image, in_place=True)
            if image.mode != 'RGB':
                working = image.convert('RGB')
                image.close()
        working.thumbnail(size)
        with io.BytesIO() as output:
            working.save(output, 'JPEG', quality=quality)
            return output.getvalue()
    finally:
        if working is not image:
            working.close()
        if oriented is not None and oriented is not image and oriented is not working:
            oriented.close()
        image.close()
